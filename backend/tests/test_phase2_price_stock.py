"""Phase 2 item 2.13 (P2-18 / S3-F6/F7): cheapest-price and stock-scan fixes.

- The price-element leg used to return the CHEAPEST price-classed amount
  on the page — on a page listing cheaper related products, that was the
  wrong product's price. Now it prefers the price closest to the <h1>
  product name (cheapest only when there is no h1), and a price with no
  name is returned flagged validated=False.
- The stock scan used to check positive phrases ("available", "in
  stock") before negative ones, so "currently unavailable" read as
  in_stock. Negatives now win, and the html path checks JSON-LD Offer
  availability, then og:availability meta, then main-content phrases.
"""
from __future__ import annotations

from app.generalized_extraction import extract_generalized, extract_stock_status
from app.monitor_check import extract_visible


def _price(html: str):
    return extract_visible(html).get("price_info") or {}


# ---------------------------------------------------------------------------
# Price-element leg: proximity to the product name
# ---------------------------------------------------------------------------

def test_213_price_closest_to_h1_wins_over_cheaper_related_product():
    # The related product's cheaper price sits far down the page,
    # after a long description — as on a real product page — so it
    # is outside the price block around the product's own price.
    description = "A rugged two-person tent for all seasons. " * 20
    html = (
        "<html><head><title>Trailhead Tent</title></head><body><main>"
        "<h1>Trailhead Tent</h1>"
        "<span class=\"price\">\u20b97,499</span>"
        f"<p>{description}</p>"
        "<section><h2>You may also like</h2>"
        "<span class=\"price\">\u20b9499</span></section>"
        "</main></body></html>"
    )
    info = _price(html)
    assert info["price"] == 7499, "the \u20b9499 accessory price must not win over the product price"
    assert info["source"] == "price-element"
    assert info["name"] == "Trailhead Tent"
    assert info["validated"] is True


def test_213_price_without_h1_falls_back_to_cheapest():
    html = (
        "<html><head><title>Shop</title></head><body><main>"
        "<span class=\"price\">\u20b97,499</span>"
        "<span class=\"price\">\u20b9499</span>"
        "</main></body></html>"
    )
    info = _price(html)
    assert info["price"] == 499
    assert info["source"] == "price-element"


def test_213_nameless_price_is_flagged_unvalidated():
    # No <h1>, no og:title, no JSON-LD name: a price is still returned
    # (the page does carry a price element) but it must be flagged.
    html = (
        "<html><body><main>"
        "<span class=\"price\">\u20b91,299</span>"
        "</main></body></html>"
    )
    info = _price(html)
    assert info["price"] == 1299
    assert info["name"] is None
    assert info["validated"] is False


def test_213_semantic_leg_flags_nameless_price_unvalidated():
    # data-price candidates with no product name anywhere.
    html = (
        "<html><body><main>"
        "<div data-price=\"1299\" data-currency=\"INR\">Buy</div>"
        "</main></body></html>"
    )
    obs = extract_generalized(html, host="no-name.example")
    info = obs.get("price_info") or {}
    assert info["price"] == 1299
    assert info["name"] is None
    assert info["validated"] is False


# ---------------------------------------------------------------------------
# Stock scan: negatives before positives; JSON-LD + meta first
# ---------------------------------------------------------------------------

def test_213_out_of_stock_beats_in_stock_wording():
    assert extract_stock_status(
        {"text": "This item is out of stock. More in stock soon — check back."}
    ) == "out_of_stock"
    assert extract_stock_status({"text": "Currently unavailable, but similar items are available"}) == "out_of_stock"
    assert extract_stock_status({"text": "Sold out — join the waitlist for availability"}) == "out_of_stock"


def test_213_in_stock_still_detected_when_no_negative_present():
    assert extract_stock_status({"text": "In stock, ready to ship"}) == "in_stock"
    assert extract_stock_status({"text": "Available to order now"}) == "in_stock"
    assert extract_stock_status({"text": "Pre-order now, ships in June"}) == "preorder"


def test_213_json_ld_availability_wins_over_text():
    html = (
        "<html><head>"
        "<script type=\"application/ld+json\">"
        "{\"@type\": \"Product\", \"name\": \"Trailhead Tent\", "
        "\"offers\": {\"@type\": \"Offer\", \"price\": 7499, "
        "\"availability\": \"https://schema.org/OutOfStock\"}}"
        "</script></head><body><main><h1>Trailhead Tent</h1>"
        "<p>In stock now!</p></main></body></html>"
    )
    assert extract_stock_status(None, html) == "out_of_stock"


def test_213_json_ld_in_stock_wins_over_out_of_stock_text():
    html = (
        "<html><head>"
        "<script type=\"application/ld+json\">"
        "{\"@type\": \"Product\", \"name\": \"Trailhead Tent\", "
        "\"offers\": {\"@type\": \"Offer\", \"price\": 7499, "
        "\"availability\": \"https://schema.org/InStock\"}}"
        "</script></head><body><main><h1>Trailhead Tent</h1>"
        "<p>Sorry, out of stock.</p></main></body></html>"
    )
    assert extract_stock_status(None, html) == "in_stock"


def test_213_meta_availability_used_when_no_json_ld():
    html = (
        "<html><head>"
        "<meta property=\"og:availability\" content=\"out of stock\">"
        "</head><body><main><h1>Trailhead Tent</h1>"
        "<p>In stock now!</p></main></body></html>"
    )
    assert extract_stock_status(None, html) == "out_of_stock"


def test_213_stock_scan_uses_main_content_not_footer():
    # "In stock" only in the <footer> boilerplate must not rescue a
    # main-content "out of stock"; and vice versa the footer must not
    # condemn an in-stock product.
    html = (
        "<html><body>"
        "<main><h1>Trailhead Tent</h1><p>Sorry, this item is out of stock.</p></main>"
        "<footer><p>Most items are in stock and ship fast.</p></footer>"
        "</body></html>"
    )
    assert extract_stock_status(None, html) == "out_of_stock"
