"""Generalized information extraction — Stream B (§3).

No website-specific selector is ever the *only* way to get a value.
The pipeline, in precedence order, is the same on every site:

    1. Structured metadata — JSON-LD Product/Offer (incl. ``@graph``),
       microdata ``itemprop=price``, ``og:price:amount`` /
       ``product:price:amount`` meta. (Reused from
       :func:`app.monitor_check.extract_visible` — the one place that
       logic lives.)
    2. Generic semantic DOM — ``data-price`` / ``data-amount``
       attributes, ``aria-label`` / ``role`` information, price-named
       classes. These are *generic* patterns (any site may use them),
       not per-site selectors: no hostname ever appears in this
       module's extraction code.
    3. Accessibility information — the observation's ``elements``
       list (accessible names) and any ``accessibility`` block the
       browser leg attached.
    4. OCR / visual perception text — accepted only with
       product-name corroboration, never as a bare currency scan.
    5. Generic spec tables — ``<table>`` header/value rows, for
       non-price facts (specs, availability). Again generic HTML
       semantics, not site structure.

Website-specific adapters are an *optional optimization only*:
:func:`register_site_adapter` lets a caller add a per-host hint
that runs AFTER the generalized pipeline has failed, and the
pipeline must succeed on unseen sites with no adapter registered
(the tests prove exactly that on two invented sites). A site that
needs its adapter to work is a bug in the generalized pipeline,
not a supported configuration — the same rule as
:mod:`app.site_hints` (advisory only, live page is truth).

A price is valid only when it comes from a validated structured
field (see :func:`app.monitor_check.extract_product_price`): never
the first currency-looking number in body text. The one exception
is OCR text, where the price must sit next to the product name in
the same text (corroboration), because an OCR screenshot has no
DOM structure to validate against.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Optional

from .monitor_check import _amount_from_text, _parse_amount, _VisibleTextParser, _walk_json_ld, extract_visible

__all__ = [
    "extract_generalized",
    "extract_accessibility_info",
    "extract_price_from_ocr_text",
    "extract_stock_status",
    "extract_spec_table",
    "parse_watch_request",
    "WatchObjective",
    "register_site_adapter",
    "site_adapter_for_host",
]

# ---------------------------------------------------------------------------
# Generic semantic-DOM extraction (no hostnames, no site selectors)
# ---------------------------------------------------------------------------

# Generic data attributes any storefront may use for a price.
_DATA_PRICE_ATTRS = ("data-price", "data-amount", "data-current-price", "data-sale-price")
# aria-labels that name a price: "Price: ₹1,299", "₹1,299", "Sale price ₹999".
_ARIA_PRICE_RE = re.compile(
    r"(?:price|cost|amount)\s*[:\-]?\s*(₹|\$|£|€|Rs\.?|INR|USD|EUR|GBP)?\s*"
    r"([0-9][0-9.,]*)|^(₹|\$|£|€)\s*([0-9][0-9.,]*)", re.I)
_CURRENCY_SYMBOLS = {"₹": "INR", "$": "USD", "£": "GBP", "€": "EUR"}


class _SemanticParser(HTMLParser):
    """Collect generic semantic price signals from raw HTML.

    Only three generic mechanisms: ``data-*`` price attributes,
    ``aria-label`` / ``title`` / ``alt`` text that names a price, and
    ``<table>`` header/value rows. Nothing here names a site, a
    class, or an id.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.data_prices: list[tuple[float, str | None]] = []
        self.aria_prices: list[tuple[float, str | None]] = []
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.tables: list[list[list[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        for attr in _DATA_PRICE_ATTRS:
            raw = attrs_dict.get(attr)
            if raw:
                value = _parse_amount(raw)
                if value is not None:
                    currency = None
                    for symbol, code in _CURRENCY_SYMBOLS.items():
                        if symbol in raw:
                            currency = code
                    self.data_prices.append((value, currency))
        for attr in ("aria-label", "title", "alt"):
            label = attrs_dict.get(attr)
            if label:
                value, currency = _amount_from_text(label)
                if value is not None and (
                        "price" in label.lower() or "cost" in label.lower()
                        or re.match(r"^\s*(₹|\$|£|€)", label)):
                    self.aria_prices.append((value, currency))
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("th", "td") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._cell is not None and self._row is not None:
            self._row.append(" ".join(" ".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if any(cell for cell in self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def extract_spec_table(html_text: str) -> dict[str, str]:
    """Generic ``<table>`` header/value rows -> ``{header: value}``.

    Works on any site that marks up specs as a table; two-column
    rows only, first cell is the key. No site knowledge.
    """
    parser = _SemanticParser()
    parser.feed(html_text or "")
    parser.close()
    specs: dict[str, str] = {}
    for table in parser.tables:
        for row in table:
            if len(row) >= 2 and row[0] and row[1]:
                specs[row[0].strip()] = row[1].strip()
    return specs


def extract_accessibility_info(observation: dict[str, Any] | None) -> dict[str, Any]:
    """Price / element info from accessibility information.

    Reads the observation's ``elements`` list (accessible names from
    the parser) and any ``accessibility`` block, and returns the
    cheapest price-named accessible name, if any. An accessible name
    is only a price when it *names* a price ("Price: ₹1,299") or is
    a bare currency amount — a bare number in a label is not one.
    """
    out: dict[str, Any] = {"elements": [], "price": None, "currency": None}
    if not isinstance(observation, dict):
        return out
    elements = list(observation.get("elements") or [])
    a11y = observation.get("accessibility")
    if isinstance(a11y, dict):
        elements.extend(a11y.get("elements") or [])
    out["elements"] = elements[:100]
    candidates: list[tuple[float, str | None]] = []
    for label in elements:
        if not isinstance(label, str):
            continue
        value, currency = _amount_from_text(label)
        if value is None:
            continue
        if "price" in label.lower() or "cost" in label.lower() \
                or re.match(r"^\s*(₹|\$|£|€)", label):
            candidates.append((value, currency))
    if candidates:
        value, currency = sorted(candidates, key=lambda c: c[0])[0]
        out["price"] = value
        out["currency"] = currency
    return out


# ---------------------------------------------------------------------------
# OCR price (corroborated only)
# ---------------------------------------------------------------------------

def extract_price_from_ocr_text(text: str, *, product_name: str | None = None) -> dict[str, Any] | None:
    """A price from OCR text — only with product-name corroboration.

    OCR has no DOM structure, so a bare currency amount in the text
    proves nothing: it could be an MRP, a shipping fee, or another
    product. The price is accepted only when the (known) product
    name appears in the same OCR text — the name ties the amount to
    the product — or when the caller passes no name AND the text
    contains exactly one currency amount (a single-product screen).
    Returns ``{"price", "currency"}`` or None.
    """
    if not text or not isinstance(text, str):
        return None
    amounts = re.findall(
        r"(₹|\$|£|€|(?:Rs\.?|INR|USD|EUR|GBP)\s*)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if not amounts:
        return None
    if product_name:
        # The name must appear in the OCR text (first 40 chars match
        # is enough: OCR misreads single characters).
        name_words = [w for w in re.split(r"\W+", product_name.lower()) if len(w) > 2]
        haystack = text.lower()
        matched = sum(1 for word in name_words if word in haystack)
        if name_words and matched < max(1, len(name_words) // 2):
            return None
    elif len(amounts) != 1:
        return None
    symbol, raw = amounts[0]
    value = _parse_amount(raw)
    if value is None:
        return None
    symbol = symbol.strip()
    currency = _CURRENCY_SYMBOLS.get(symbol) or (
        symbol.upper() if symbol.upper() in {"INR", "USD", "EUR", "GBP"} else None)
    return {"price": value, "currency": currency}


# ---------------------------------------------------------------------------
# Stock status (generic signals only)
# ---------------------------------------------------------------------------

_AVAILABILITY_MAP = {
    # 2.13: NEGATIVE phrases first — "unavailable" contains
    # "available" as a substring, so a positives-first scan read
    # "currently unavailable" as in_stock. Order: out_of_stock,
    # preorder, then in_stock.
    "outofstock": "out_of_stock", "out of stock": "out_of_stock",
    "unavailable": "out_of_stock", "sold out": "out_of_stock",
    "preorder": "preorder", "pre-order": "preorder",
    "instock": "in_stock", "in stock": "in_stock", "available": "in_stock",
}


def _availability_from_value(value: Any) -> str:
    """Map a JSON-LD / meta availability value to a stock status.

    Accepts schema.org URLs ("https://schema.org/OutOfStock"), bare
    names ("InStock"), or dicts ({"@id": ...} / {"name": ...}).
    Unknown values map to "unknown", never to in_stock.
    """
    if isinstance(value, dict):
        value = value.get("@id") or value.get("name") or ""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    lowered = value.strip().lower()
    if any(p in lowered for p in ("outofstock", "out of stock", "unavailable", "sold out")):
        return "out_of_stock"
    if any(p in lowered for p in ("preorder", "pre-order")):
        return "preorder"
    if any(p in lowered for p in ("instock", "in stock", "available")):
        return "in_stock"
    return "unknown"


def _json_ld_availability(parser: _VisibleTextParser) -> str:
    """First definitive Offer availability in the page's JSON-LD."""
    for doc in parser.ld_json:
        nodes: list[dict[str, Any]] = []
        _walk_json_ld(doc, nodes)
        for node in nodes:
            if not isinstance(node, dict):
                continue
            types = node.get("@type")
            type_list = types if isinstance(types, list) else [types]
            offers: Any = None
            if "Offer" in type_list:
                offers = node
            elif "offers" in node:
                offers = node.get("offers")
            if offers is None:
                continue
            if isinstance(offers, list):
                offers = offers[0] if offers else None
            if isinstance(offers, dict) and "availability" in offers:
                status = _availability_from_value(offers.get("availability"))
                if status != "unknown":
                    return status
    return "unknown"


def extract_stock_status(observation: dict[str, Any] | None, html_text: str | None = None) -> str:
    """``in_stock`` / ``out_of_stock`` / ``preorder`` / ``unknown``.

    Sources, in order: JSON-LD Offer ``availability`` (schema.org
    URL or name), ``og:availability`` / ``product:availability``
    meta, then the generic phrases "in stock" / "out of stock" /
    "sold out" in the page's main text (negatives first — a page
    saying both "out of stock" and "in stock" is out of stock).
    No site selectors.
    """
    if html_text:
        # 2.13: the JSON-LD + meta checks the docstring promised but
        # the code never performed. The parser also yields the
        # main-content text (extract_visible scopes "text" to
        # <main>/<article> when present), so the phrase scan below is
        # main-content scoped, not whole-page.
        parser = _VisibleTextParser()
        parser.feed(html_text)
        parser.close()
        status = _json_ld_availability(parser)
        if status != "unknown":
            return status
        for key in ("og:availability", "product:availability"):
            meta_val = parser.meta.get(key)
            if meta_val:
                status = _availability_from_value(meta_val)
                if status != "unknown":
                    return status
        text = (parser.result().get("text") or "").lower()
        for phrase, status in _AVAILABILITY_MAP.items():
            if phrase in text:
                return status
        return "unknown"
    if isinstance(observation, dict):
        text = (observation.get("text") or "").lower()
        if text:
            for phrase, status in _AVAILABILITY_MAP.items():
                if phrase in text:
                    return status
    return "unknown"


# ---------------------------------------------------------------------------
# Site adapters: optional optimization only, never a dependency
# ---------------------------------------------------------------------------

_SiteAdapter = Callable[[str], dict[str, Any] | None]
_site_adapters: dict[str, _SiteAdapter] = {}


def register_site_adapter(host: str, adapter: _SiteAdapter) -> None:
    """Register an optional per-host optimization. It runs ONLY
    after the generalized pipeline returns no price — a site that
    needs its adapter is a generalized-pipeline bug, not a
    supported configuration."""
    _site_adapters[host.lower().strip().lstrip(".")] = adapter


def site_adapter_for_host(host: str | None) -> _SiteAdapter | None:
    if not host:
        return None
    host = host.lower().strip().lstrip(".")
    best: _SiteAdapter | None = None
    best_len = -1
    for domain, adapter in _site_adapters.items():
        if host == domain or host.endswith("." + domain):
            if len(domain) > best_len:
                best, best_len = adapter, len(domain)
    return best


# ---------------------------------------------------------------------------
# Generalized extraction entry point
# ---------------------------------------------------------------------------

def extract_generalized(html_text: str, *, host: str | None = None,
                        ocr_text: str | None = None,
                        product_name: str | None = None) -> dict[str, Any]:
    """Extract a product observation from HTML with no site knowledge.

    Runs the generalized pipeline (structured metadata, then generic
    semantic DOM, then accessibility info, then OCR text), and only
    then — if every generalized leg failed — an optional registered
    site adapter. The returned dict is the ``extract_visible`` shape
    plus ``extraction_method`` (which leg produced the price) and
    ``specs`` / ``stock_status`` when found.
    """
    observation = extract_visible(html_text or "")
    price_info = observation.get("price_info") or {}
    method = price_info.get("source") if price_info.get("price") is not None else None

    # The base parser is order-sensitive for microdata currency (a
    # priceCurrency meta AFTER the price element leaves currency
    # None). Fill a missing currency from a generic semantic
    # candidate carrying the SAME amount — the amount is already
    # validated; only the currency label is borrowed.
    if method is not None and price_info.get("currency") is None:
        _sem = _SemanticParser()
        _sem.feed(html_text or "")
        _sem.close()
        for value, currency in _sem.data_prices + _sem.aria_prices:
            if value == price_info.get("price") and currency:
                price_info["currency"] = currency
                observation["price_info"] = price_info
                break

    if method is None:
        semantic = _SemanticParser()
        semantic.feed(html_text or "")
        semantic.close()
        candidates: list[tuple[float, str | None, str]] = []
        for value, currency in semantic.data_prices:
            candidates.append((value, currency, "data-attribute"))
        for value, currency in semantic.aria_prices:
            candidates.append((value, currency, "accessibility"))
        if candidates:
            value, currency, leg = sorted(candidates, key=lambda c: c[0])[0]
            name = price_info.get("name") or observation.get("product_name")
            observation["price_info"] = {"price": value, "currency": currency,
                                         "name": name, "source": leg,
                                         "validated": name is not None}
            observation["price"] = value
            method = leg

    if method is None:
        a11y = extract_accessibility_info(observation)
        if a11y.get("price") is not None:
            name = price_info.get("name") or observation.get("product_name")
            observation["price_info"] = {"price": a11y["price"],
                                         "currency": a11y.get("currency"),
                                         "name": name, "source": "accessibility",
                                         "validated": name is not None}
            observation["price"] = a11y["price"]
            method = "accessibility"

    if method is None and ocr_text:
        ocr_price = extract_price_from_ocr_text(
            ocr_text, product_name=product_name or observation.get("product_name"))
        if ocr_price is not None:
            name = price_info.get("name") or observation.get("product_name")
            observation["price_info"] = {"price": ocr_price["price"],
                                         "currency": ocr_price.get("currency"),
                                         "name": name, "source": "ocr",
                                         "validated": name is not None}
            observation["price"] = ocr_price["price"]
            method = "ocr"

    if method is None and host:
        adapter = site_adapter_for_host(host)
        if adapter is not None:
            try:
                adapted = adapter(html_text or "")
            except Exception:
                adapted = None
            if isinstance(adapted, dict) and adapted.get("price") is not None:
                name = price_info.get("name") or observation.get("product_name")
                observation["price_info"] = {"price": float(adapted["price"]),
                                             "currency": adapted.get("currency"),
                                             "name": name, "source": "site-adapter"}
                observation["price"] = float(adapted["price"])
                method = "site-adapter"

    observation["extraction_method"] = method
    observation["specs"] = extract_spec_table(html_text or "")
    observation["stock_status"] = extract_stock_status(observation, html_text)
    return observation


# ---------------------------------------------------------------------------
# Paraphrased watch requests -> one objective
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WatchObjective:
    """A normalized monitoring objective, independent of wording."""

    objective: str  # currently only "price_below"
    product: str
    threshold: float | None = None
    currency: str | None = None
    url: str | None = None


# Every pattern below maps to the SAME objective (price_below):
# the product phrase is group "p", the threshold group "t".
_WATCH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"tell me when (?P<p>.+?) (?:drops?|falls?|goes?) (?:below|under|to) "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
    re.compile(r"watch (?P<p>.+?) for a price drop(?: below "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*))?", re.I),
    re.compile(r"alert me if (?P<p>.+?) (?:goes?|drops?|falls?) (?:under|below) "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
    re.compile(r"notify me when (?P<p>.+?) (?:is|costs?|gets?) (?:under|below|less than) "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
    re.compile(r"let me know when (?P<p>.+?) (?:costs?|is) less than "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
    re.compile(r"monitor (?P<p>.+?) price(?: below "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*))?", re.I),
    re.compile(r"track (?P<p>.+?) price(?: below "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*))?", re.I),
    re.compile(r"ping me (?:when|if) (?P<p>.+?) (?:drops?|falls?|goes?) (?:below|under) "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
    # Stream D (§8, unseen task T1): stock + threshold in one ask —
    # "ping me if X shows up in stock on Flipkart for less than
    # ₹25,000". Maps to price_below on the threshold (the actionable
    # condition); stock availability has no separate objective in
    # this parser — the production spec (monitoring_spec kind=stock)
    # is where a stock-only watch belongs.
    re.compile(r"(?:tell me when|ping me (?:when|if)|notify me when|alert me if|let me know when) "
               r"(?P<p>.+?) shows? up in stock (?:.*?)for less than "
               r"(?:₹|\$|£|€|Rs\.?\s*)?(?P<t>[0-9][0-9,]*)", re.I),
)

_URL_RE = re.compile(r"https?://\S+")


def parse_watch_request(text: str) -> WatchObjective | None:
    """Normalize a paraphrased monitoring request to one objective.

    "tell me when X drops below Y", "watch X for a price drop",
    "alert me if X goes under Y", "notify me when X is under ₹Y"
    all become ``WatchObjective("price_below", product=X,
    threshold=Y)``. Returns None when the text is not a price-watch
    request at all. A URL in the text is kept as ``url``; the
    product phrase is stripped of trailing "price" / "for a price
    drop" boilerplate.
    """
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    url_match = _URL_RE.search(raw)
    url = url_match.group(0).rstrip(".,)") if url_match else None
    body = _URL_RE.sub(" ", raw).strip()
    for pattern in _WATCH_PATTERNS:
        match = pattern.search(body)
        if not match:
            continue
        product = (match.group("p") or "").strip()
        product = re.sub(r"\s+(?:price|for a price drop|for price drop)\s*$", "", product, flags=re.I)
        product = re.sub(r"^(?:the|a|an)\s+", "", product, flags=re.I).strip()
        threshold_raw = match.groupdict().get("t")
        threshold = float(threshold_raw.replace(",", "")) if threshold_raw else None
        currency = None
        if threshold is not None:
            symbol = re.search(r"(₹|\$|£|€)", body)
            currency = _CURRENCY_SYMBOLS.get(symbol.group(1)) if symbol else None
        if not product:
            return None
        return WatchObjective(objective="price_below", product=product,
                              threshold=threshold, currency=currency, url=url)
    return None
