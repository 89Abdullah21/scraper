"""Tests for WooCommerce Store API / variation helpers."""

from __future__ import annotations

import copy
import html
import json
import unittest

from scraper.engines.woo_common import (
    _normalize_attributes,
    build_woo_variants,
    extract_woo_price_info,
    normalize_woo_product,
    parse_variation_form,
    resolve_woo_attribute,
)

STORE = "https://kilnco.example"


def store_api_product() -> dict:
    return {
        "id": 501,
        "name": "Glazed Carafe",
        "slug": "glazed-carafe",
        "permalink": STORE + "/product/glazed-carafe/",
        "type": "variable",
        "sku": "CAR",
        "description": "<p>Hand-thrown carafe with a <em>glossy</em> glaze.</p><p>Dishwasher safe.</p>",
        "short_description": "<p>Small-batch stoneware.</p>",
        "prices": {
            "price": "4500",
            "regular_price": "4500",
            "sale_price": "4500",
            "currency_code": "USD",
            "currency_minor_unit": 2,
            "price_range": {"min_amount": "4500", "max_amount": "5200"},
        },
        "on_sale": False,
        "is_in_stock": True,
        "is_on_backorder": False,
        "stock_quantity": None,
        "average_rating": "4.50",
        "review_count": 12,
        "total_sales": 87,
        "weight": "1.2",
        "dimensions": {"length": "10", "width": "10", "height": "24"},
        "categories": [{"id": 1, "name": "Tableware", "slug": "tableware"}],
        "tags": [{"id": 2, "name": "Handmade", "slug": "handmade"}],
        "brands": [{"id": 3, "name": "Kiln & Co", "slug": "kiln-co"}],
        "images": [
            {"id": 9, "src": STORE + "/img/carafe.jpg", "alt": "", "name": "carafe"},
            {"id": 10, "src": STORE + "/img/carafe-2.jpg", "alt": "Carafe close-up", "name": "carafe-2"},
            {"id": 11, "src": STORE + "/img/carafe.jpg", "alt": "duplicate", "name": "dupe"},
        ],
        "attributes": [
            {
                "id": 1, "name": "Size", "taxonomy": "pa_size", "has_variations": True,
                "terms": [{"id": 1, "name": "Small", "slug": "small"}, {"id": 2, "name": "Large", "slug": "large"}],
            },
            {
                "id": 2, "name": "Glaze", "taxonomy": "pa_glaze", "has_variations": True,
                "terms": [{"id": 3, "name": "Ash", "slug": "ash"}, {"id": 4, "name": "Ocean", "slug": "ocean"}],
            },
            {
                "id": 3, "name": "Care", "taxonomy": "", "has_variations": False,
                "terms": [{"id": 5, "name": "Dishwasher safe", "slug": "dishwasher-safe"}],
            },
        ],
        "variations": [
            {"id": 5011, "sku": "CAR-L-OCEAN", "attributes": [{"name": "Size", "value": "Large"}, {"name": "Glaze", "value": "Ocean"}]},
            {"id": 5012, "sku": "CAR-S-ASH", "attributes": [{"name": "Size", "value": "Small"}, {"name": "Glaze", "value": "Ash"}]},
        ],
        "date_created": "2026-01-10T09:00:00",
        "date_modified": "2026-02-01T12:00:00",
        "featured": True,
    }


PARSED_VARIATIONS = [
    {
        "variation_id": 5011,
        "attributes": {"attribute_size": "large", "attribute_pa_glaze": "ocean"},
        "display_price": 52.0,
        "display_regular_price": 58.0,
        "is_in_stock": True,
        "is_purchasable": True,
        "variation_is_active": True,
        "variation_is_visible": True,
        "sku": "CAR-L-OCEAN",
        "image": {"full_src": STORE + "/img/carafe-large.jpg", "src": STORE + "/img/carafe-large.jpg"},
        "weight": "1.4",
        "dimensions": {"length": "11", "width": "11", "height": "26"},
    },
    {
        "variation_id": 5012,
        "attributes": {"attribute_size": "small", "attribute_pa_glaze": "ash"},
        "display_price": 45.0,
        "display_regular_price": 45.0,
        "is_in_stock": False,
        "is_purchasable": True,
        "variation_is_active": True,
        "variation_is_visible": True,
        "sku": "CAR-S-ASH",
        "image": [],
        "weight": "",
        "dimensions": {"length": "", "width": "", "height": ""},
    },
]


class WooPriceTests(unittest.TestCase):
    def test_modern_minor_units(self) -> None:
        raw = store_api_product()
        info = extract_woo_price_info(raw)
        self.assertEqual(info["price"], 45.0)
        self.assertEqual(info["price_min"], 45.0)
        self.assertEqual(info["price_max"], 52.0)
        self.assertEqual(info["regular_price"], 45.0)
        self.assertFalse(info["on_sale"])
        self.assertIsNone(info["sale_price"])
        self.assertEqual(info["currency"], "USD")

    def test_sale_is_detected_from_regular_price(self) -> None:
        raw = store_api_product()
        raw["prices"].update({"price": "3200", "regular_price": "3800", "sale_price": "3200"})
        del raw["prices"]["price_range"]
        info = extract_woo_price_info(raw)
        self.assertEqual(info["price"], 32.0)
        self.assertEqual(info["regular_price"], 38.0)
        self.assertEqual(info["sale_price"], 32.0)
        self.assertTrue(info["on_sale"])
        self.assertEqual(info["price_max"], 32.0)

    def test_zero_decimal_currency(self) -> None:
        raw = store_api_product()
        raw["prices"] = {
            "price": "1500", "regular_price": "1500", "sale_price": "1500",
            "currency_code": "JPY", "currency_minor_unit": 0,
        }
        raw["on_sale"] = False
        info = extract_woo_price_info(raw)
        self.assertEqual(info["price"], 1500.0)
        self.assertEqual(info["price_max"], 1500.0)
        self.assertEqual(info["currency"], "JPY")

    def test_legacy_top_level_shape(self) -> None:
        raw = {
            "price": "19.99", "regular_price": "24.99", "sale_price": "19.99", "on_sale": True,
            "currency": "eur", "price_range": {"min_amount": "1999", "max_amount": "2499"},
        }
        info = extract_woo_price_info(raw)
        self.assertEqual(info["price"], 19.99)
        self.assertEqual(info["regular_price"], 24.99)
        self.assertEqual(info["sale_price"], 19.99)
        self.assertTrue(info["on_sale"])
        self.assertEqual(info["price_min"], 19.99)
        self.assertEqual(info["price_max"], 24.99)
        self.assertEqual(info["currency"], "EUR")

    def test_missing_prices(self) -> None:
        info = extract_woo_price_info({"id": 1, "name": "No price"})
        self.assertIsNone(info["price"])
        self.assertIsNone(info["regular_price"])
        self.assertFalse(info["on_sale"])
        # A prices dict without "price" falls through to the legacy branch.
        info2 = extract_woo_price_info({"prices": {"currency_code": "USD"}})
        self.assertIsNone(info2["price"])


class VariationFormTests(unittest.TestCase):
    def test_parse_double_quoted_attribute(self) -> None:
        data = [{"variation_id": 5011, "attributes": {"attribute_size": "large"}, "display_price": 52.0}]
        page = '<form class="variations_form cart" data-product_variations="' + html.escape(json.dumps(data), quote=True) + '"></form>'
        parsed = parse_variation_form(page)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["variation_id"], 5011)
        self.assertEqual(parsed[0]["attributes"], {"attribute_size": "large"})

    def test_parse_single_quoted_attribute_as_wordpress_outputs_it(self) -> None:
        data = PARSED_VARIATIONS
        encoded = html.escape(json.dumps(data), quote=True).replace("&#x27;", "&#039;")
        page = "<form class='variations_form cart' data-product_variations='" + encoded + "'></form>"
        parsed = parse_variation_form(page)
        self.assertEqual([p["variation_id"] for p in parsed], [5011, 5012])
        self.assertEqual(parsed[0]["attributes"]["attribute_pa_glaze"], "ocean")

    def test_other_shapes_and_garbage(self) -> None:
        self.assertEqual(parse_variation_form(""), [])
        self.assertEqual(parse_variation_form("<p>no form here</p>"), [])
        self.assertEqual(parse_variation_form('<form data-product_variations="[]"></form>'), [])
        self.assertEqual(parse_variation_form('<form data-product_variations="not json"></form>'), [])
        # A dict wrapper around the list is unwrapped.
        wrapped = json.dumps({"variations": [{"variation_id": 1}]})
        self.assertEqual(parse_variation_form('<div data-product_variations="' + html.escape(wrapped) + '"></div>'), [{"variation_id": 1}])
        # Non-dict entries are dropped.
        mixed = json.dumps([{"variation_id": 2}, "junk", 5, None])
        self.assertEqual(len(parse_variation_form('<div data-product_variations="' + html.escape(mixed) + '"></div>')), 1)


class AttributeResolutionTests(unittest.TestCase):
    def test_resolve_names_and_terms(self) -> None:
        raw = store_api_product()
        _, lookup = _normalize_attributes(raw["attributes"])
        self.assertEqual(resolve_woo_attribute("attribute_size", "large", lookup), ("Size", "Large"))
        self.assertEqual(resolve_woo_attribute("attribute_pa_glaze", "ocean", lookup), ("Glaze", "Ocean"))
        self.assertEqual(resolve_woo_attribute("attribute_glaze", "Moonstone", lookup), ("Glaze", "Moonstone"))
        self.assertEqual(resolve_woo_attribute("attribute_size", "", lookup), ("Size", "Any"))
        # Unknown attribute keys are prettified.
        self.assertEqual(resolve_woo_attribute("attribute_gift_wrap", "yes", lookup), ("Gift Wrap", "yes"))
        self.assertEqual(resolve_woo_attribute("attribute_bundle", "", lookup), ("Bundle", "Any"))


class WooNormalizationTests(unittest.TestCase):
    def test_variable_product_with_enriched_variations(self) -> None:
        p = normalize_woo_product(copy.deepcopy(store_api_product()), STORE, parsed_variations=copy.deepcopy(PARSED_VARIATIONS))
        assert p is not None
        self.assertEqual(p["id"], "501")
        self.assertEqual(p["platform"], "woocommerce")
        self.assertEqual(p["title"], "Glazed Carafe")
        self.assertEqual(p["handle"], "glazed-carafe")
        self.assertEqual(p["product_url"], STORE + "/product/glazed-carafe/")
        self.assertEqual(p["currency"], "USD")
        self.assertEqual(p["source"], {"platform": "woocommerce", "method": "store_api"})

        # Priced variants drive the range: cheapest 45 (not on sale), highest 52.
        self.assertEqual(p["price"], 45.0)
        self.assertEqual(p["price_min"], 45.0)
        self.assertEqual(p["price_max"], 52.0)
        self.assertEqual(p["regular_price"], 45.0)
        self.assertIsNone(p["sale_price"])
        self.assertFalse(p["on_sale"])

        self.assertTrue(p["in_stock"])
        self.assertEqual(p["stock_status"], "in_stock")
        self.assertEqual(p["sku"], "CAR")
        self.assertEqual(p["vendor"], "Kiln & Co")
        self.assertEqual(p["brand"], "Kiln & Co")
        self.assertEqual(p["categories"], ["Tableware"])
        self.assertEqual(p["tags"], ["Handmade"])
        self.assertEqual(p["rating"], 4.5)
        self.assertEqual(p["review_count"], 12)
        self.assertEqual(p["total_sales"], 87)
        self.assertEqual(p["weight"], 1.2)
        self.assertEqual(p["dimensions"], {"length": 10.0, "width": 10.0, "height": 24.0})
        self.assertEqual(p["created_at"], "2026-01-10T09:00:00")
        self.assertEqual(p["updated_at"], "2026-02-01T12:00:00")
        self.assertTrue(p["featured"])
        self.assertEqual(p["extra"]["type"], "variable")

        # Attributes keep API order and skip duplicates; options are only the variation attributes.
        self.assertEqual(
            p["attributes"],
            [
                {"name": "Size", "values": ["Small", "Large"]},
                {"name": "Glaze", "values": ["Ash", "Ocean"]},
                {"name": "Care", "values": ["Dishwasher safe"]},
            ],
        )
        self.assertEqual(
            p["options"],
            [{"name": "Size", "values": ["Small", "Large"]}, {"name": "Glaze", "values": ["Ash", "Ocean"]}],
        )

        # Images: deduplicated; alt falls back to the product title.
        self.assertEqual([img["src"] for img in p["images"]], [STORE + "/img/carafe.jpg", STORE + "/img/carafe-2.jpg"])
        self.assertEqual(p["images"][0]["alt"], "Glazed Carafe")
        self.assertEqual(p["images"][1]["alt"], "Carafe close-up")
        self.assertEqual(p["featured_image"], STORE + "/img/carafe.jpg")

        self.assertIn("Hand-thrown carafe", p["description"])
        self.assertNotIn("<em>", p["description"])
        self.assertEqual(p["short_description"], "Small-batch stoneware.")
        self.assertIn("<em>glossy</em>", p["description_html"])

        self.assertEqual(len(p["variants"]), 2)
        large, small = p["variants"]
        self.assertEqual(large["id"], "5011")
        self.assertEqual(large["title"], "Large / Ocean")
        self.assertEqual(large["sku"], "CAR-L-OCEAN")
        self.assertEqual(large["options"], {"Size": "Large", "Glaze": "Ocean"})
        self.assertEqual(large["price"], 52.0)
        self.assertEqual(large["regular_price"], 58.0)
        self.assertEqual(large["sale_price"], 52.0)
        self.assertTrue(large["on_sale"])
        self.assertTrue(large["in_stock"])
        self.assertEqual(large["stock_status"], "in_stock")
        self.assertEqual(large["weight"], 1.4)
        self.assertEqual(large["dimensions"], {"length": 11.0, "width": 11.0, "height": 26.0})
        self.assertEqual(large["image"], STORE + "/img/carafe-large.jpg")
        self.assertEqual(large["position"], 1)

        self.assertEqual(small["id"], "5012")
        self.assertEqual(small["title"], "Small / Ash")
        self.assertEqual(small["sku"], "CAR-S-ASH")
        self.assertEqual(small["price"], 45.0)
        self.assertEqual(small["regular_price"], 45.0)
        self.assertIsNone(small["sale_price"])
        self.assertFalse(small["on_sale"])
        self.assertFalse(small["in_stock"])
        self.assertEqual(small["stock_status"], "out_of_stock")
        self.assertEqual(small["image"], STORE + "/img/carafe.jpg")  # falls back to featured image
        self.assertIsNone(small["dimensions"])
        self.assertEqual(small["position"], 2)

    def test_variable_product_without_variation_enrichment(self) -> None:
        p = normalize_woo_product(copy.deepcopy(store_api_product()), STORE)
        assert p is not None
        # Falls back to the API price range; variant entries have no prices yet.
        self.assertEqual(p["price"], 45.0)
        self.assertEqual(p["price_max"], 52.0)
        self.assertEqual(len(p["variants"]), 2)
        first = p["variants"][0]
        self.assertEqual(first["id"], "5011")
        self.assertEqual(first["options"], {"Size": "Large", "Glaze": "Ocean"})
        self.assertEqual(first["title"], "Large / Ocean")
        self.assertEqual(first["sku"], "CAR-L-OCEAN")
        self.assertIsNone(first["price"])
        self.assertIsNone(first["in_stock"])
        self.assertEqual(first["stock_status"], "unknown")

    def test_simple_product_default_variant(self) -> None:
        raw = {
            "id": 502,
            "name": "Ash Serving Bowl",
            "slug": "ash-serving-bowl",
            "permalink": STORE + "/product/ash-serving-bowl/",
            "type": "simple",
            "sku": "BOWL-ASH",
            "global_unique_id": "0012345678905",
            "prices": {
                "price": "3200", "regular_price": "3800", "sale_price": "3200",
                "currency_code": "USD", "currency_minor_unit": 2,
            },
            "on_sale": True,
            "is_in_stock": True,
            "stock_quantity": 4,
            "categories": [], "tags": [], "images": [],
        }
        p = normalize_woo_product(raw, STORE)
        assert p is not None
        self.assertEqual(p["price"], 32.0)
        self.assertEqual(p["price_max"], 32.0)
        self.assertEqual(p["regular_price"], 38.0)
        self.assertEqual(p["sale_price"], 32.0)
        self.assertTrue(p["on_sale"])
        self.assertEqual(p["stock_quantity"], 4)
        self.assertIsNone(p["featured_image"])
        self.assertEqual(p["options"], [])
        self.assertEqual(len(p["variants"]), 1)
        variant = p["variants"][0]
        self.assertEqual(variant["id"], "502-default")
        self.assertEqual(variant["title"], "Default")
        self.assertEqual(variant["sku"], "BOWL-ASH")
        self.assertEqual(variant["gtin"], "0012345678905")
        self.assertEqual(variant["price"], 32.0)
        self.assertEqual(variant["regular_price"], 38.0)
        self.assertTrue(variant["in_stock"])
        self.assertEqual(variant["stock_quantity"], 4)
        self.assertEqual(p["extra"]["type"], "simple")

    def test_backorder_and_out_of_stock_status(self) -> None:
        raw = copy.deepcopy(store_api_product())
        raw.update({"type": "simple", "is_in_stock": True, "is_on_backorder": True})
        p = normalize_woo_product(raw, STORE)
        assert p is not None
        self.assertEqual(p["stock_status"], "on_backorder")
        self.assertTrue(p["in_stock"])

        raw.update({"is_in_stock": False, "is_on_backorder": False})
        p2 = normalize_woo_product(raw, STORE)
        assert p2 is not None
        self.assertEqual(p2["stock_status"], "out_of_stock")
        self.assertFalse(p2["in_stock"])

        raw.update({"is_in_stock": None})
        p3 = normalize_woo_product(raw, STORE)
        assert p3 is not None
        self.assertIsNone(p3["in_stock"])
        self.assertEqual(p3["stock_status"], "unknown")

    def test_build_variants_with_missing_variation_id(self) -> None:
        # Variation JSON without variation_id gets a synthetic id and does not collide.
        parsed = [{"attributes": {"attribute_size": "Large", "attribute_pa_glaze": "Ocean"}, "display_price": 50}]
        raw = store_api_product()
        raw["variations"] = []
        product = normalize_woo_product(copy.deepcopy(raw), STORE, parsed_variations=parsed)
        assert product is not None
        self.assertEqual(len(product["variants"]), 1)
        self.assertEqual(product["variants"][0]["id"], "501-v1")
        self.assertEqual(product["variants"][0]["price"], 50.0)

    def test_malformed_input(self) -> None:
        self.assertIsNone(normalize_woo_product({}, STORE))
        self.assertIsNone(normalize_woo_product({"id": None}, STORE))
        # Even a bare product still yields one placeholder default variant with unknown values.
        variants = build_woo_variants({}, None, {}, {}, "x", "1", None)
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]["id"], "1-default")
        self.assertIsNone(variants[0]["price"])
        self.assertIsNone(variants[0]["in_stock"])
        self.assertEqual(variants[0]["stock_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
