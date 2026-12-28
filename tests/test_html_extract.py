"""Tests for HTML product extraction (JSON-LD, microdata, Open Graph, WooCommerce markup)."""

from __future__ import annotations

import html
import json
import unittest

from bs4 import BeautifulSoup

from scraper.engines.html_extract import (
    extract_jsonld_products,
    extract_microdata,
    extract_opengraph,
    parse_html_product,
)
from tests.helpers import html_page, jsonld_script

PAGE_URL = "https://willow.example/products/willow-lamp"


class JsonLdExtractionTests(unittest.TestCase):
    def test_graph_product_with_price_specification(self) -> None:
        graph = {
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "Organization", "@id": "https://willow.example/#org", "name": "Willow Home"},
                {"@type": "WebSite", "name": "Willow Home"},
                {
                    "@type": "Product",
                    "name": "Willow Lamp",
                    "description": "Warm oak lamp with a linen shade.",
                    "sku": "WL-01",
                    "mpn": "MPN-991",
                    "gtin13": "0012345678905",
                    "brand": {"@type": "Brand", "name": "Willow Home"},
                    "category": "Lighting > Lamps",
                    "keywords": "lamp, oak, lighting",
                    "image": ["/img/lamp-1.jpg", {"@type": "ImageObject", "url": "https://cdn.willow.example/lamp-2.jpg"}],
                    "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4.7", "reviewCount": "23"},
                    "additionalProperty": [{"@type": "PropertyValue", "name": "Material", "value": "Oak"}],
                    "offers": {
                        "@type": "Offer",
                        "url": PAGE_URL,
                        "priceSpecification": {"@type": "PriceSpecification", "price": "89.00", "priceCurrency": "EUR"},
                        "availability": "https://schema.org/InStock",
                        "priceValidUntil": "2027-01-01",
                    },
                },
            ],
        }
        html = html_page(
            "Willow Lamp | Willow Home",
            '<h1>Willow Lamp</h1><p>Warm oak lamp with a linen shade.</p>',
            head='<link rel="canonical" href="' + PAGE_URL + '">' + jsonld_script(graph),
        )
        p = parse_html_product(html, PAGE_URL, platform="generic")
        assert p is not None
        self.assertEqual(p["platform"], "generic")
        self.assertEqual(p["title"], "Willow Lamp")
        self.assertEqual(p["handle"], "willow-lamp")
        self.assertEqual(p["product_url"], PAGE_URL)
        self.assertEqual(p["source"], {"platform": "generic", "method": "html"})
        self.assertTrue(p["id"].startswith("willow-lamp-"))  # no productID -> URL-derived slug + short hash

        self.assertEqual(p["price"], 89.0)
        self.assertEqual(p["price_max"], 89.0)
        self.assertEqual(p["regular_price"], 89.0)
        self.assertIsNone(p["sale_price"])
        self.assertFalse(p["on_sale"])
        self.assertEqual(p["currency"], "EUR")
        self.assertTrue(p["in_stock"])
        self.assertEqual(p["stock_status"], "in_stock")

        self.assertEqual(p["sku"], "WL-01")
        self.assertEqual(p["gtin"], "0012345678905")
        self.assertEqual(p["brand"], "Willow Home")
        self.assertEqual(p["vendor"], "Willow Home")
        self.assertEqual(p["categories"], ["Lighting", "Lamps"])
        self.assertEqual(p["product_type"], "Lighting")
        self.assertEqual(p["tags"], ["lamp", "oak", "lighting"])
        self.assertEqual(
            p["images"][0]["src"], "https://willow.example/img/lamp-1.jpg"
        )
        self.assertEqual(p["images"][1]["src"], "https://cdn.willow.example/lamp-2.jpg")
        self.assertEqual(p["featured_image"], "https://willow.example/img/lamp-1.jpg")
        self.assertEqual(p["rating"], 4.7)
        self.assertEqual(p["review_count"], 23)
        self.assertEqual(p["description"], "Warm oak lamp with a linen shade.")
        self.assertIn({"name": "Material", "values": ["Oak"]}, p["attributes"])
        self.assertEqual(p["extra"]["mpn"], "MPN-991")
        self.assertEqual(p["extra"]["valid_until"], "2027-01-01")
        self.assertEqual(p["extra"]["offers_count"], 1)

        # Single real-world product gets one default variant mirroring the product fields.
        self.assertEqual(len(p["variants"]), 1)
        v = p["variants"][0]
        self.assertEqual(v["id"], p["id"] + "-default")
        self.assertEqual(v["title"], "Default")
        self.assertEqual(v["price"], 89.0)
        self.assertTrue(v["in_stock"])
        self.assertEqual(v["sku"], "WL-01")

    def test_aggregate_offer_range(self) -> None:
        node = {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Linen Cushion",
            "offers": {
                "@type": "AggregateOffer",
                "lowPrice": "10.00",
                "highPrice": "25.50",
                "priceCurrency": "GBP",
                "availability": "https://schema.org/OutOfStock",
            },
        }
        html = html_page("Linen Cushion", jsonld_script(node), head="")
        p = parse_html_product(html, "https://willow.example/products/linen-cushion")
        assert p is not None
        self.assertEqual(p["price"], 10.0)
        self.assertEqual(p["price_max"], 25.5)
        self.assertEqual(p["currency"], "GBP")
        self.assertFalse(p["in_stock"])
        self.assertEqual(p["stock_status"], "out_of_stock")
        self.assertEqual(p["product_url"], "https://willow.example/products/linen-cushion")

    def test_multiple_offers_use_min_and_max(self) -> None:
        node = {
            "@type": "Product",
            "name": "Gift Set",
            "offers": [
                {"@type": "Offer", "price": "12.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"},
                {"@type": "Offer", "price": 18.5, "priceCurrency": "USD"},
            ],
        }
        p = parse_html_product(html_page("Gift Set", jsonld_script(node)), "https://shop.example/p/gift-set")
        assert p is not None
        self.assertEqual(p["price"], 12.0)
        self.assertEqual(p["price_max"], 18.5)
        self.assertEqual(p["extra"]["offers_count"], 2)
        self.assertTrue(p["in_stock"])

    def test_product_group_has_variant(self) -> None:
        group = {
            "@context": "https://schema.org",
            "@type": "ProductGroup",
            "name": "Merino Tee",
            "productGroupID": "PG-1",
            "description": "Ultra-fine merino t-shirt.",
            "brand": {"name": "Alpine Threads"},
            "hasVariant": [
                {
                    "@type": "Product", "sku": "TEE-INK-S", "name": "Merino Tee - Ink / S",
                    "color": "Ink", "size": "S", "image": "/img/tee-ink.jpg",
                    "offers": {"@type": "Offer", "price": "68.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"},
                },
                {
                    "@type": "Product", "sku": "TEE-MOSS-M", "name": "Merino Tee - Moss / M",
                    "color": "Moss", "size": "M",
                    "offers": {"@type": "Offer", "price": "72.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"},
                },
                {
                    "@type": "Product", "sku": "TEE-INK-L", "name": "Merino Tee - Ink / L",
                    "color": "Ink", "size": "L",
                    "offers": {"@type": "Offer", "price": "58.00", "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock"},
                },
            ],
        }
        url = "https://alpine.example/products/merino-tee"
        p = parse_html_product(html_page("Merino Tee", jsonld_script(group)), url)
        assert p is not None
        self.assertEqual(p["title"], "Merino Tee")
        self.assertEqual(p["price"], 58.0)       # cheapest variant
        self.assertEqual(p["price_max"], 72.0)   # most expensive variant
        self.assertEqual(p["regular_price"], 58.0)
        self.assertEqual(p["currency"], "USD")   # picked up from variant offers
        self.assertTrue(p["in_stock"])           # at least one variant is available
        self.assertEqual(p["brand"], "Alpine Threads")
        self.assertEqual(len(p["variants"]), 3)

        v1, v2, v3 = p["variants"]
        self.assertEqual(v1["id"], "TEE-INK-S")
        self.assertEqual(v1["title"], "Merino Tee - Ink / S")
        self.assertEqual(v1["options"], {"Color": "Ink", "Size": "S"})
        self.assertEqual(v1["price"], 68.0)
        self.assertTrue(v1["in_stock"])
        self.assertEqual(v1["image"], "https://alpine.example/img/tee-ink.jpg")
        self.assertEqual(v2["price"], 72.0)
        self.assertEqual(v3["price"], 58.0)
        self.assertFalse(v3["in_stock"])
        self.assertEqual(v3["stock_status"], "out_of_stock")

        self.assertEqual(p["options"], [{"name": "Color", "values": ["Ink", "Moss"]}, {"name": "Size", "values": ["S", "M", "L"]}])
        self.assertEqual(p["images"][0]["src"], "https://alpine.example/img/tee-ink.jpg")

    def test_multiple_scripts_malformed_skipped_and_best_node_wins(self) -> None:
        weak = {"@type": "Product", "name": "Weak Product"}
        strong = {
            "@type": "Product", "name": "Strong Product", "sku": "S-1",
            "offers": {"price": "5.00", "priceCurrency": "USD"},
        }
        scripts = (
            '<script type="application/ld+json">{not valid json</script>'
            + jsonld_script(weak)
            + jsonld_script(strong)
        )
        soup = BeautifulSoup(html_page("x", scripts), "lxml")
        nodes = extract_jsonld_products(soup)
        self.assertEqual([n["name"] for n in nodes], ["Strong Product", "Weak Product"])
        # CDATA-style commenting and trailing semicolons are tolerated.
        commented = '<script type="application/ld+json"><!-- ' + json.dumps(strong) + '; --></script>'
        self.assertEqual(len(extract_jsonld_products(BeautifulSoup(html_page("x", commented), "lxml"))), 1)


class MicrodataAndOpenGraphTests(unittest.TestCase):
    MICRO_HTML = """
    <div itemscope itemtype="https://schema.org/Product">
      <h1 itemprop="name">Canvas Tote</h1>
      <img itemprop="image" src="/img/tote.jpg" alt="Canvas tote">
      <span itemprop="sku">TOTE-01</span>
      <span itemprop="brand" itemscope itemtype="https://schema.org/Brand"><span itemprop="name">Harbor Goods</span></span>
      <span itemprop="category">Bags</span>
      <p itemprop="description">Rugged 16oz canvas tote.</p>
      <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
        <meta itemprop="price" content="42.50">
        <meta itemprop="priceCurrency" content="USD">
        <link itemprop="availability" href="https://schema.org/InStock">
      </div>
      <div itemprop="aggregateRating" itemscope itemtype="https://schema.org/AggregateRating">
        <meta itemprop="ratingValue" content="4.2"><meta itemprop="reviewCount" content="8">
      </div>
    </div>
    """
    URL = "https://harbor.example/shop/canvas-tote"

    def test_microdata_product(self) -> None:
        soup = BeautifulSoup(html_page("Canvas Tote", self.MICRO_HTML), "lxml")
        micro = extract_microdata(soup, self.URL)
        self.assertEqual(micro["name"], "Canvas Tote")
        self.assertEqual(micro["price"], 42.5)
        self.assertEqual(micro["currency"], "USD")
        self.assertEqual(micro["availability"], "https://schema.org/InStock")
        self.assertEqual(micro["brand"], "Harbor Goods")
        self.assertEqual(micro["rating"], 4.2)
        self.assertEqual(micro["review_count"], 8)

        p = parse_html_product(html_page("Canvas Tote", self.MICRO_HTML), self.URL)
        assert p is not None
        self.assertEqual(p["title"], "Canvas Tote")
        self.assertEqual(p["price"], 42.5)
        self.assertEqual(p["regular_price"], 42.5)
        self.assertEqual(p["currency"], "USD")
        self.assertTrue(p["in_stock"])
        self.assertEqual(p["sku"], "TOTE-01")
        self.assertEqual(p["brand"], "Harbor Goods")
        self.assertEqual(p["categories"], ["Bags"])
        self.assertEqual(p["images"][0]["src"], "https://harbor.example/img/tote.jpg")
        self.assertEqual(p["rating"], 4.2)
        self.assertEqual(p["review_count"], 8)
        self.assertEqual(p["description"], "Rugged 16oz canvas tote.")
        self.assertTrue(p["id"].startswith("canvas-tote-"))

    def test_opengraph_only_product(self) -> None:
        head = (
            '<meta property="og:title" content="Ember Candle">'
            '<meta property="og:description" content="Cedar and smoke, hand-poured.">'
            '<meta property="og:image" content="/img/ember.jpg">'
            '<meta property="og:image" content="https://cdn.ember.example/ember-2.jpg">'
            '<meta property="og:url" content="https://ember.example/p/ember-candle">'
            '<meta property="product:price:amount" content="24.00">'
            '<meta property="product:price:currency" content="usd">'
            '<meta property="product:availability" content="in stock">'
            '<meta property="product:brand" content="Ember">'
            '<meta property="product:retailer_item_id" content="CAN-3">'
            '<meta property="og:site_name" content="Ember Goods">'
        )
        html = html_page("Ember Candle", "", head=head)
        soup = BeautifulSoup(html, "lxml")
        og = extract_opengraph(soup, "https://ember.example/p/ember-candle")
        self.assertEqual(og["title"], "Ember Candle")
        self.assertEqual(og["price"], 24.0)
        self.assertEqual(og["currency"], "USD")
        self.assertEqual(
            og["images"], ["https://ember.example/img/ember.jpg", "https://cdn.ember.example/ember-2.jpg"]
        )

        p = parse_html_product(html, "https://ember.example/p/ember-candle")
        assert p is not None
        self.assertEqual(p["title"], "Ember Candle")
        self.assertEqual(p["price"], 24.0)
        self.assertEqual(p["regular_price"], 24.0)
        self.assertEqual(p["currency"], "USD")
        self.assertTrue(p["in_stock"])
        self.assertEqual(p["stock_status"], "in_stock")
        self.assertEqual(p["brand"], "Ember")
        self.assertEqual(p["sku"], "CAN-3")
        self.assertEqual(p["description"], "Cedar and smoke, hand-poured.")
        self.assertEqual(p["product_url"], "https://ember.example/p/ember-candle")
        self.assertTrue(p["id"].startswith("ember-candle-"))
        self.assertEqual(len(p["images"]), 2)


WOO_PAGE_URL = "https://kilnco.example/product/glazed-carafe/"


def woo_product_page(jsonld_price: str = "45.00", extra_jsonld: dict | None = None, parsed_variations: list | None = None) -> str:
    offers = {
        "@type": "AggregateOffer",
        "lowPrice": jsonld_price,
        "highPrice": "52.00",
        "priceCurrency": "USD",
        "availability": "https://schema.org/InStock",
    }
    node = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Glazed Carafe - Kiln & Co",
        "sku": "CAR",
        "brand": {"name": "Kiln & Co"},
        "offers": offers,
    }
    if extra_jsonld:
        node.update(extra_jsonld)
    if parsed_variations is None:
        parsed_variations = [
            {
                "variation_id": 5011, "attributes": {"attribute_size": "large", "attribute_pa_glaze": "ocean"},
                "display_price": 52.0, "display_regular_price": 58.0, "is_in_stock": True, "is_purchasable": True,
                "variation_is_active": True, "variation_is_visible": True, "sku": "CAR-L-OCEAN",
                "image": {"full_src": WOO_PAGE_URL + "img/carafe-large.jpg"},
            },
            {
                "variation_id": 5012, "attributes": {"attribute_size": "small", "attribute_pa_glaze": "ash"},
                "display_price": 45.0, "display_regular_price": 45.0, "is_in_stock": False, "is_purchasable": True,
                "variation_is_active": True, "variation_is_visible": True, "sku": "CAR-S-ASH", "image": [],
            },
        ]
    variations_attr = html.escape(json.dumps(parsed_variations), quote=True) if parsed_variations else "[]"
    body = (
        '<div id="product-501" class="product type-product post-501">'
        '<div class="woocommerce-product-gallery">'
        '<a class="woocommerce-product-gallery__image" href="https://kilnco.example/img/carafe.jpg">'
        '<img src="https://kilnco.example/img/carafe-thumb.jpg" data-large_image="https://kilnco.example/img/carafe.jpg" alt="Glazed carafe"></a>'
        '<a class="woocommerce-product-gallery__image" href="https://kilnco.example/img/carafe-2.jpg">'
        '<img src="https://kilnco.example/img/carafe-2-thumb.jpg" data-large_image="https://kilnco.example/img/carafe-2.jpg"></a>'
        "</div>"
        '<div class="summary entry-summary">'
        '<h1 class="product_title entry-title">Glazed Carafe</h1>'
        '<p class="price"><del aria-hidden="true"><span class="woocommerce-Price-amount amount">$58.00</span></del> '
        '<ins aria-hidden="true"><span class="woocommerce-Price-amount amount">$52.00</span></ins></p>'
        '<div class="woocommerce-product-details__short-description"><p>Small-batch <strong>stoneware</strong>.</p></div>'
        '<p class="stock in-stock">In stock</p>'
        '<form class="variations_form cart" data-product_variations="' + variations_attr + '"></form>'
        "</div>"
        '<div class="woocommerce-tabs"><div id="tab-description" class="woocommerce-Tabs-panel">'
        "<h2>Description</h2><p>Hand-thrown carafe with a <em>glossy</em> glaze.</p><ul><li>Dishwasher safe</li></ul></div></div>"
        '<table class="woocommerce-product-attributes shop_attributes">'
        '<tr class="woocommerce-product-attributes-item"><th>Size</th><td>Large, Small</td></tr>'
        '<tr class="woocommerce-product-attributes-item"><th>Glaze</th><td>Ash, Ocean</td></tr>'
        "</table>"
        '<span class="sku">CAR</span>'
        '<span class="posted_in">Category: <a href="/product-category/tableware/">Tableware</a></span>'
        '<span class="tagged_as">Tag: <a href="/product-tag/handmade/">Handmade</a></span>'
        "</div>"
        + jsonld_script(node)
    )
    return html_page(
        "Glazed Carafe - Kiln & Co",
        body,
        head='<meta property="og:type" content="product">',
        body_attrs='class="product-template-default single single-product postid-501 woocommerce woocommerce-page"',
    )


class WooCommerceHtmlTests(unittest.TestCase):
    def test_woo_product_page_prefers_h1_and_enriches_variants(self) -> None:
        p = parse_html_product(woo_product_page(), WOO_PAGE_URL, platform="woocommerce", default_currency="EUR")
        assert p is not None
        self.assertEqual(p["platform"], "woocommerce")
        self.assertEqual(p["id"], "501")  # from the postid-501 body class
        self.assertEqual(p["title"], "Glazed Carafe")  # h1 wins over the JSON-LD name with site suffix
        self.assertEqual(p["currency"], "USD")  # JSON-LD offer currency wins over the default
        self.assertEqual(p["price"], 45.0)  # cheapest real variant
        self.assertEqual(p["price_max"], 52.0)
        self.assertEqual(p["regular_price"], 45.0)
        self.assertFalse(p["on_sale"])
        self.assertTrue(p["in_stock"])
        self.assertEqual(p["stock_status"], "in_stock")
        self.assertEqual(p["sku"], "CAR")
        self.assertEqual(p["brand"], "Kiln & Co")
        self.assertEqual(p["categories"], ["Tableware"])
        self.assertEqual(p["tags"], ["Handmade"])
        self.assertEqual(p["source"], {"platform": "woocommerce", "method": "html"})

        self.assertEqual(
            p["attributes"],
            [{"name": "Size", "values": ["Large", "Small"]}, {"name": "Glaze", "values": ["Ash", "Ocean"]}],
        )
        self.assertIn("Hand-thrown carafe with a glossy glaze.", p["description"])
        self.assertIn("Dishwasher safe", p["description"])
        self.assertNotIn("<em>", p["description"])
        self.assertEqual(p["short_description"], "Small-batch stoneware.")

        # Gallery images (full-size hrefs) come first, then JSON-LD images (none), deduplicated.
        self.assertEqual(
            [img["src"] for img in p["images"]],
            ["https://kilnco.example/img/carafe.jpg", "https://kilnco.example/img/carafe-2.jpg"],
        )

        self.assertEqual(len(p["variants"]), 2)
        large, small = p["variants"]
        self.assertEqual(large["id"], "5011")
        self.assertEqual(large["title"], "Large / Ocean")
        self.assertEqual(large["options"], {"Size": "Large", "Glaze": "Ocean"})
        self.assertEqual(large["price"], 52.0)
        self.assertEqual(large["regular_price"], 58.0)
        self.assertTrue(large["on_sale"])
        self.assertTrue(large["in_stock"])
        self.assertEqual(large["image"], WOO_PAGE_URL + "img/carafe-large.jpg")
        self.assertEqual(small["id"], "5012")
        self.assertEqual(small["title"], "Small / Ash")
        self.assertEqual(small["price"], 45.0)
        self.assertFalse(small["in_stock"])
        self.assertEqual(small["stock_status"], "out_of_stock")
        self.assertEqual(small["image"], "https://kilnco.example/img/carafe.jpg")

    def test_woo_sale_price_from_markup_when_variations_absent(self) -> None:
        html = woo_product_page(
            jsonld_price="52.00",
            extra_jsonld={"offers": {"@type": "Offer", "price": "52.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}},
            parsed_variations=[],
        )
        p = parse_html_product(html, WOO_PAGE_URL, platform="woocommerce")
        assert p is not None
        # No real variants: the single default variant mirrors the product and the <del>/<ins> markup gives the regular price.
        self.assertEqual(p["price"], 52.0)
        self.assertEqual(p["regular_price"], 58.0)
        self.assertEqual(p["sale_price"], 52.0)
        self.assertTrue(p["on_sale"])
        self.assertEqual(p["price_max"], 52.0)
        self.assertEqual(len(p["variants"]), 1)
        self.assertEqual(p["variants"][0]["id"], "501-default")
        self.assertEqual(p["variants"][0]["price"], 52.0)
        self.assertEqual(p["variants"][0]["regular_price"], 58.0)

    def test_woo_archive_page_is_not_a_product(self) -> None:
        archive = html_page(
            "Shop - Kiln & Co",
            '<h1 class="page-title">Shop</h1><ul class="products"><li class="product type-product">'
            '<h2>Glazed Carafe</h2><span class="price"><span class="amount">$9.90</span></span></li></ul>',
            body_attrs='class="archive post-type-archive post-type-archive-product woocommerce-shop woocommerce woocommerce-page"',
        )
        self.assertIsNone(parse_html_product(archive, "https://kilnco.example/shop/", platform="woocommerce"))

        # Even with JSON-LD CollectionPage/BreadcrumbList and price fragments it must be ignored.
        archive_with_ld = html_page(
            "Shop",
            '<h1>Shop</h1><span class="price">$9.90</span>'
            + jsonld_script({"@context": "https://schema.org", "@type": "CollectionPage", "name": "Shop"}),
            body_attrs='class="archive woocommerce-shop woocommerce"',
        )
        self.assertIsNone(parse_html_product(archive_with_ld, "https://kilnco.example/shop/", platform="woocommerce"))

    def test_product_page_missing_markup_returns_none(self) -> None:
        self.assertIsNone(parse_html_product("", WOO_PAGE_URL, platform="woocommerce"))
        self.assertIsNone(parse_html_product("<html><body><h1>Shop</h1></body></html>", WOO_PAGE_URL, platform="woocommerce"))
        self.assertIsNone(parse_html_product("<html><body><p>Nothing</p></body></html>", "https://x.example/p/1", platform="generic"))


if __name__ == "__main__":
    unittest.main()
