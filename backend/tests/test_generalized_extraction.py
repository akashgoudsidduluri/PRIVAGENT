"""Generalized extraction (Stream B §3) — unseen sites, paraphrases.

The two product sites below are INVENTED for this test file and
appear nowhere else in the repo (no Flipkart / Onida / Amazon
fixture is reused as proof): Northwind Outdoors (a tent shop) and
BluePeak Cycles (a bike shop). The generalized pipeline must
extract their prices with NO site adapter registered and NO
hostname-specific code — the same code path that would run on any
site. Labels: all tests are FIXTURE (fresh HTML strings) except
the OCR tests, which call a pure function on literal text (no
tesseract binary needed) and are labelled UNIT.
"""
from __future__ import annotations

import pytest

from app.generalized_extraction import (
    WatchObjective,
    extract_accessibility_info,
    extract_generalized,
    extract_price_from_ocr_text,
    extract_spec_table,
    extract_stock_status,
    parse_watch_request,
    register_site_adapter,
)

# ---------------------------------------------------------------------------
# Unseen site 1: Northwind Outdoors — JSON-LD product, spec table.
# ---------------------------------------------------------------------------

_NORTHWIND_HTML = """<html><head><title>Trailhead 2-Person Tent — Northwind Outdoors</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Trailhead 2-Person Tent",
 "offers": {"@type": "Offer", "price": "7499", "priceCurrency": "INR",
            "availability": "https://schema.org/InStock"}}
</script></head>
<body><main><h1>Trailhead 2-Person Tent</h1>
<p>In stock — ships in 2 days. A feather-light shelter for two.</p>
<table><tr><th>Capacity</th><td>2 person</td></tr>
<tr><th>Weight</th><td>2.1 kg</td></tr>
<tr><th>Season</th><td>3-season</td></tr></table>
</main></body></html>"""

# ---------------------------------------------------------------------------
# Unseen site 2: BluePeak Cycles — NO JSON-LD; microdata + generic
# data-price attribute + price-named aria-label. A second variant
# strips the microdata to prove the data-attribute leg alone works.
# ---------------------------------------------------------------------------

_BLUEPEAK_HTML = """<html><head><title>Summit Ridge 29er — BluePeak Cycles</title>
<meta property="og:title" content="Summit Ridge 29er Mountain Bike"></head>
<body><main><h1>Summit Ridge 29er Mountain Bike</h1>
<div itemscope itemtype="https://schema.org/Product">
  <span itemprop="price" content="54999">₹54,999</span>
  <meta itemprop="priceCurrency" content="INR">
</div>
<div data-price="54999" data-currency="INR">Sale price this week</div>
<button aria-label="Price: ₹54,999">Add to cart</button>
<table><tr><th>Frame</th><td>Aluminium 6061</td></tr>
<tr><th>Wheel size</th><td>29 inch</td></tr></table>
</main></body></html>"""

_BLUEPEAK_NO_MICRODATA_HTML = """<html><head><title>Summit Ridge 29er — BluePeak Cycles</title></head>
<body><main><h1>Summit Ridge 29er Mountain Bike</h1>
<div data-price="54999" data-currency="INR">Sale price this week</div>
<button aria-label="Price: ₹54,999">Add to cart</button>
</main></body></html>"""


# ---------------------------------------------------------------------------
# Unseen websites (FIXTURE)
# ---------------------------------------------------------------------------

def test_unseen_site_json_ld_price_and_specs():
    obs = extract_generalized(_NORTHWIND_HTML, host="northwind-outdoors.example")
    assert obs["price_info"]["price"] == 7499
    assert obs["price_info"]["currency"] == "INR"
    assert obs["price_info"]["name"] == "Trailhead 2-Person Tent"
    assert obs["extraction_method"] == "json-ld"
    assert obs["specs"] == {"Capacity": "2 person", "Weight": "2.1 kg", "Season": "3-season"}
    assert obs["stock_status"] == "in_stock"


def test_unseen_site_microdata_price_no_json_ld():
    obs = extract_generalized(_BLUEPEAK_HTML, host="bluepeak-cycles.example")
    assert obs["price_info"]["price"] == 54999
    assert obs["price_info"]["currency"] == "INR"
    assert obs["extraction_method"] == "microdata"
    assert obs["specs"] == {"Frame": "Aluminium 6061", "Wheel size": "29 inch"}


def test_unseen_site_data_attribute_leg_without_microdata_or_json_ld():
    obs = extract_generalized(_BLUEPEAK_NO_MICRODATA_HTML, host="bluepeak-cycles.example")
    assert obs["price_info"]["price"] == 54999
    assert obs["extraction_method"] == "data-attribute"


def test_unseen_site_no_price_is_honest():
    html = ("<html><head><title>Trail Journal — Northwind Outdoors</title></head>"
            "<body><main><h1>Trail Journal</h1><p>Stories from the trail.</p>"
            "</main></body></html>")
    obs = extract_generalized(html, host="northwind-outdoors.example")
    assert obs.get("price_info", {}).get("price") is None
    assert obs["extraction_method"] is None


def test_unseen_site_first_currency_number_in_text_is_never_the_price():
    # A page whose body mentions "₹999 shipping" and "₹499 accessory"
    # but has no structured price field must NOT report 499 or 999.
    html = ("<html><head><title>Trailhead Tent — Northwind Outdoors</title></head>"
            "<body><main><h1>Trailhead Tent</h1>"
            "<p>Shipping ₹999. Add a footprint for ₹499.</p>"
            "</main></body></html>")
    obs = extract_generalized(html, host="northwind-outdoors.example")
    assert obs.get("price_info", {}).get("price") is None


def test_site_adapter_runs_only_after_generalized_pipeline_fails():
    # With no adapter, this host's bare page yields no price.
    html = ("<html><head><title>Odd Shop</title></head><body>"
            "<main><h1>Odd Gadget</h1><p>Buy it now.</p></main></body></html>")
    assert extract_generalized(html, host="odd-shop.example").get(
        "price_info", {}).get("price") is None
    register_site_adapter("odd-shop.example",
                          lambda _html: {"price": 1234, "currency": "INR"})
    obs = extract_generalized(html, host="odd-shop.example")
    assert obs["price_info"]["price"] == 1234
    assert obs["extraction_method"] == "site-adapter"


def test_spec_table_is_generic_not_site_specific():
    html = ("<html><body><table><tr><th>Author</th><td>Someone</td></tr>"
            "<tr><th>Pages</th><td>312</td></tr></table></body></html>")
    assert extract_spec_table(html) == {"Author": "Someone", "Pages": "312"}


def test_stock_status_out_of_stock_and_unknown():
    assert extract_stock_status({"text": "Sorry, this item is out of stock"}) == "out_of_stock"
    assert extract_stock_status({"text": "A plain page with no stock words"}) == "unknown"
    assert extract_stock_status(None) == "unknown"


def test_accessibility_info_reads_price_named_labels():
    a11y = extract_accessibility_info(
        {"elements": ["Price: ₹1,299", "Add to cart", "Search"]})
    assert a11y["price"] == 1299
    assert a11y["currency"] == "INR"
    assert extract_accessibility_info({"elements": ["Add to cart"]})["price"] is None


# ---------------------------------------------------------------------------
# OCR price corroboration (UNIT — pure function on literal text)
# ---------------------------------------------------------------------------

def test_ocr_price_accepted_with_product_name_corroboration():
    result = extract_price_from_ocr_text(
        "Trailhead 2-Person Tent\nPrice ₹7,499\nIn stock",
        product_name="Trailhead 2-Person Tent")
    assert result == {"price": 7499, "currency": "INR"}


def test_ocr_price_rejected_without_name_match():
    # The OCR text shows a different product's price: no corroboration.
    assert extract_price_from_ocr_text(
        "Other Gadget\nPrice ₹7,499", product_name="Trailhead 2-Person Tent") is None


def test_ocr_price_single_amount_without_name():
    assert extract_price_from_ocr_text("₹1,299 only") == {"price": 1299, "currency": "INR"}
    # Two amounts and no product name: ambiguous, reject.
    assert extract_price_from_ocr_text("₹1,299 or ₹999 shipping") is None


# ---------------------------------------------------------------------------
# Paraphrased requests -> the same objective (UNIT)
# ---------------------------------------------------------------------------

_PARAPHRASES = [
    ("tell me when Trailhead Tent drops below 5000", None),
    ("watch Trailhead Tent for a price drop below ₹5000", "INR"),
    ("alert me if Trailhead Tent goes under ₹5000", "INR"),
    ("notify me when Trailhead Tent is under ₹5000", "INR"),
    ("let me know when Trailhead Tent costs less than ₹5000", "INR"),
    ("monitor Trailhead Tent price below ₹5000", "INR"),
    ("track Trailhead Tent price below ₹5000", "INR"),
    ("ping me when Trailhead Tent falls below ₹5000", "INR"),
]


@pytest.mark.parametrize("text,currency", _PARAPHRASES)
def test_paraphrases_map_to_same_objective(text, currency):
    obj = parse_watch_request(text)
    assert obj == WatchObjective(objective="price_below", product="Trailhead Tent",
                                 threshold=5000.0, currency=currency, url=None)


def test_paraphrase_without_threshold_still_parses():
    obj = parse_watch_request("watch Trailhead Tent for a price drop")
    assert obj is not None
    assert obj.objective == "price_below"
    assert obj.product == "Trailhead Tent"
    assert obj.threshold is None


def test_paraphrase_keeps_url():
    obj = parse_watch_request(
        "tell me when Trailhead Tent drops below 5000 https://northwind.example/tent")
    assert obj is not None
    assert obj.threshold == 5000.0
    assert obj.url == "https://northwind.example/tent"


def test_non_watch_request_returns_none():
    assert parse_watch_request("what is the weather today") is None
    assert parse_watch_request("") is None
    assert parse_watch_request("open my inbox") is None
