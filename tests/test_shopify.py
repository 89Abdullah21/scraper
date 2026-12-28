"""Tests for Shopify product normalisation (products.json -> unified schema)."""

from __future__ import annotations

import copy
import unittest

from scraper.engines.shopify import _split_tags, normalize_shopify_product

STORE = "https://pinepeak.example"

IMG1 = "https://cdn.shopify.com/s/files/1/0001/pack-forest.jpg?v=1"
IMG2 = "https://cdn.shopify.com/s/files/1/0001/pack-detail.jpg?v=2"

TRAIL_PACK = {
    "id": 1001,
    "title": "Trail Pack 30L",
    "handle": "trail-pack-30l",
    "body_html": "<p>Roomy <strong>30L</strong> pack.</p><ul><li>Light</li><li>Durable</li></ul><script>evil()</script>",
    "vendor": "Pine & Peak",
    "product_type": "Backpacks",
    "tags": ["hiking", "bags", "Hiking"],
    "created_at": "2026-03-01T10:00:00-05:00",
    "updated_at": "2026-03-05T11:30:00-05:00",
    "published_at": "2026-03-02T09:00:00-05:00",
    "options": [
        {"name": "Size", "position": 2, "values": ["M", "L"]},
        {"name": "Color", "position": 1, "values": ["Forest", "Sand"]},
    ],
    "variants": [
        {
            "id": 10011, "title": "Forest / M", "option1": "Forest", "option2": "M", "option3": None,
            "sku": "TP-FOR-M", "price": "120.00", "compare_at_price": "150.00", "available": True,
            "grams": 900, "position": 1, "barcode": "0012345678905",
            "featured_image": {"src": IMG1},
        },
        {
            "id": 10012, "title": "Forest / L", "option1": "Forest", "option2": "L", "option3": None,
            "sku": "TP-FOR-L", "price": "120.00", "compare_at_price": None, "available": False,
            "grams": 950, "position": 2, "barcode": "",
            "featured_image": None,
        },
        {
            "id": 10013, "title": "Sand / L", "option1": "Sand", "option2": "L", "option3": None,
            "sku": "TP-SAND-L", "price": "135.50", "compare_at_price": "135.50", "available": True,
            "grams": 960, "position": 3, "barcode": None,
            "featured_image": {"src": IMG2},
        },
    ],
    "images": [
        {"id": 1, "src": IMG1, "position": 1, "alt": "Trail pack in forest", "width": 1200, "height": 1200, "variant_ids": [10011, 10012]},
        {"id": 2, "src": IMG2, "position": 2, "alt": None, "width": 800, "height": 800, "variant_ids": []},
        {"id": 3, "src": IMG1, "position": 3, "alt": "duplicate", "width": 1200, "height": 1200, "variant_ids": []},
    ],
}

MUG = {
    "id": 1002,
    "title": "Café Mug — 12oz",
    "handle": "cafe-mug",
    "body_html": "",
    "vendor": "Pine & Peak",
    "product_type": "",
    "tags": "kitchen, enamel, Kitchen",
    "options": [{"name": "Title", "position": 1, "values": ["Default Title"]}],
    "variants": [
        {
            "id": 10021, "title": "Default Title", "option1": "Default Title", "option2": None, "option3": None,
            "sku": "", "price": "18.00", "compare_at_price": None, "available": False,
            "grams": 0, "position": 1, "barcode": None, "featured_image": None,
        }
    ],
    "images": [],
}


class ShopifyNormalizationTests(unittest.TestCase):
    def test_variable_product(self) -> None:
        p = normalize_shopify_product(copy.deepcopy(TRAIL_PACK), STORE, "usd")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["id"], "1001")
        self.assertEqual(p["platform"], "shopify")
        self.assertEqual(p["title"], "Trail Pack 30L")
        self.assertEqual(p["handle"], "trail-pack-30l")
        self.assertEqual(p["product_url"], STORE + "/products/trail-pack-30l")
        self.assertEqual(p["vendor"], "Pine & Peak")
        self.assertEqual(p["brand"], "Pine & Peak")
        self.assertEqual(p["product_type"], "Backpacks")
        self.assertEqual(p["categories"], ["Backpacks"])
        self.assertEqual(p["tags"], ["hiking", "bags"])
        self.assertEqual(p["currency"], "USD")
        self.assertEqual(p["source"], {"platform": "shopify", "method": "products_json"})

        # Cheapest variant drives product price; compare_at_price becomes the regular price.
        self.assertEqual(p["price"], 120.0)
        self.assertEqual(p["price_max"], 135.5)
        self.assertEqual(p["regular_price"], 150.0)
        self.assertEqual(p["sale_price"], 120.0)
        self.assertTrue(p["on_sale"])
        self.assertTrue(p["in_stock"])
        self.assertEqual(p["stock_status"], "in_stock")
        self.assertEqual(p["sku"], "TP-FOR-M")
        self.assertEqual(p["gtin"], "0012345678905")
        self.assertEqual(p["weight"], 900.0)
        self.assertEqual(p["weight_unit"], "g")

        # Options are sorted by position and deduplicated.
        self.assertEqual(
            p["options"],
            [{"name": "Color", "values": ["Forest", "Sand"]}, {"name": "Size", "values": ["M", "L"]}],
        )

        self.assertEqual(len(p["variants"]), 3)
        first, second, third = p["variants"]
        self.assertEqual(first["id"], "10011")
        self.assertEqual(first["options"], {"Color": "Forest", "Size": "M"})
        self.assertEqual(first["price"], 120.0)
        self.assertEqual(first["regular_price"], 150.0)
        self.assertEqual(first["sale_price"], 120.0)
        self.assertTrue(first["on_sale"])
        self.assertTrue(first["in_stock"])
        self.assertEqual(first["weight"], 900.0)
        self.assertEqual(first["image"], IMG1)
        self.assertEqual(first["gtin"], "0012345678905")

        self.assertEqual(second["options"], {"Color": "Forest", "Size": "L"})
        self.assertFalse(second["in_stock"])
        self.assertEqual(second["stock_status"], "out_of_stock")
        self.assertFalse(second["on_sale"])
        self.assertIsNone(second["sale_price"])
        self.assertEqual(second["regular_price"], 120.0)
        self.assertIsNone(second["image"])

        self.assertEqual(third["price"], 135.5)
        self.assertFalse(third["on_sale"])  # compare_at_price equal to price is not a sale
        self.assertEqual(third["image"], IMG2)

        # Images: deduplicated and ordered by position.
        self.assertEqual([img["src"] for img in p["images"]], [IMG1, IMG2])
        self.assertEqual(p["images"][0]["alt"], "Trail pack in forest")
        self.assertEqual(p["images"][1]["alt"], "Trail Pack 30L")  # falls back to product title
        self.assertEqual(p["images"][0]["variant_ids"], ["10011", "10012"])
        self.assertEqual(p["featured_image"], IMG1)

        # Description HTML is sanitised to readable plain text.
        self.assertNotIn("evil", p["description"])
        self.assertIn("Roomy 30L pack.", p["description"])
        self.assertIn("Light", p["description"])
        self.assertIn("Durable", p["description"])
        self.assertIn("<strong>30L</strong>", p["description_html"])
        self.assertEqual(p["short_description"], "")
        self.assertEqual(p["created_at"], "2026-03-01T10:00:00-05:00")
        self.assertEqual(p["scraped_at"][-1], "Z")

    def test_single_variant_out_of_stock_product(self) -> None:
        p = normalize_shopify_product(copy.deepcopy(MUG), STORE)
        assert p is not None
        self.assertEqual(p["title"], "Café Mug — 12oz")
        self.assertEqual(p["tags"], ["kitchen", "enamel"])
        self.assertEqual(p["categories"], [])
        self.assertEqual(p["product_type"], "")
        self.assertEqual(p["price"], 18.0)
        self.assertEqual(p["price_max"], 18.0)
        self.assertEqual(p["regular_price"], 18.0)
        self.assertFalse(p["on_sale"])
        self.assertIsNone(p["sale_price"])
        self.assertFalse(p["in_stock"])
        self.assertEqual(p["stock_status"], "out_of_stock")
        self.assertEqual(p["images"], [])
        self.assertIsNone(p["featured_image"])
        self.assertEqual(p["description"], "")
        self.assertEqual(p["options"], [{"name": "Title", "values": ["Default Title"]}])
        variant = p["variants"][0]
        self.assertEqual(variant["title"], "Default Title")
        self.assertEqual(variant["options"], {"Title": "Default Title"})
        self.assertFalse(variant["in_stock"])
        self.assertEqual(p["sku"], "")

    def test_handle_is_url_encoded(self) -> None:
        raw = copy.deepcopy(MUG)
        raw["handle"] = "café mug/12oz"
        p = normalize_shopify_product(raw, STORE)
        assert p is not None
        self.assertEqual(p["product_url"], STORE + "/products/caf%C3%A9%20mug%2F12oz")

    def test_missing_price_and_malformed_records(self) -> None:
        raw = copy.deepcopy(MUG)
        raw["variants"][0]["price"] = "not-a-price"
        p = normalize_shopify_product(raw, STORE)
        assert p is not None
        self.assertIsNone(p["price"])
        self.assertIsNone(p["price_max"])
        self.assertIsNone(p["regular_price"])
        self.assertFalse(p["on_sale"])
        self.assertEqual(p["variants"][0]["price"], None)

        for bad in (None, {}, {"id": None}, {"title": "no id"}, []):
            self.assertIsNone(normalize_shopify_product(bad, STORE))  # type: ignore[arg-type]

    def test_split_tags(self) -> None:
        self.assertEqual(_split_tags("a, b ,a, ,c"), ["a", "b", "c"])
        self.assertEqual(_split_tags(["x", "x", " y "]), ["x", "y"])
        self.assertEqual(_split_tags(None), [])
        self.assertEqual(_split_tags(42), [])


if __name__ == "__main__":
    unittest.main()
