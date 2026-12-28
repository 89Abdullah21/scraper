"""Tests for shared parsing helpers."""

from __future__ import annotations

import unittest

from scraper.common import (
    availability_to_bool,
    clean_text,
    dedupe_strings,
    domain_from_url,
    html_to_text,
    minor_to_major,
    money_round,
    normalize_url,
    parse_price_text,
    safe_filename,
    slugify,
)


class NormalizeUrlTests(unittest.TestCase):
    def test_adds_https_and_strips_trailing_slash(self) -> None:
        self.assertEqual(normalize_url("Example.com/"), "https://example.com")
        self.assertEqual(normalize_url("  shop.example.com/products/ "), "https://shop.example.com/products/")
        self.assertEqual(normalize_url("http://localhost:8080/"), "http://localhost:8080")
        self.assertEqual(normalize_url("https://Shop.Example.com:443/a?b=1#frag"), "https://shop.example.com:443/a?b=1")

    def test_rejects_bad_input(self) -> None:
        for bad in ("", "   ", None, 123, "ftp://example.com", "not a url", "https://", "http://localhost:99999"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_url(bad)

    def test_domain_from_url(self) -> None:
        self.assertEqual(domain_from_url("https://www.Box2Pac.com/shop/"), "box2pac.com")
        self.assertEqual(domain_from_url("http://localhost:8080"), "localhost")


class PriceParsingTests(unittest.TestCase):
    def test_parse_price_text_locales(self) -> None:
        cases = {
            "RM 39.00": 39.0,
            "1.299,00 €": 1299.0,
            "$1,299.00": 1299.0,
            "1,299.00": 1299.0,
            "1 299,50 kr": 1299.5,
            "€39,–": 39.0,
            "39.99": 39.99,
            "1.299": 1299.0,
            "12,5": 12.5,
            "1,234,567": 1234567.0,
            "1.234.567": 1234567.0,
            "<span class=\"amount\">$&nbsp;48.00</span>": 48.0,
            "Free": None,
            "": None,
            None: None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(parse_price_text(raw), expected)

    def test_numeric_passthrough(self) -> None:
        self.assertEqual(parse_price_text(19.999), 19.999)
        self.assertEqual(parse_price_text("19.999"), 19999.0)  # three digits after a dot read as thousands
        self.assertEqual(parse_price_text("19.995"), 19995.0)
        self.assertEqual(parse_price_text(0), 0.0)
        self.assertIsNone(parse_price_text(True))

    def test_minor_units(self) -> None:
        self.assertEqual(minor_to_major("4500", 2), 45.0)
        self.assertEqual(minor_to_major(450, 2), 4.5)
        self.assertEqual(minor_to_major("4500", 0), 4500.0)
        self.assertEqual(minor_to_major("4500", None), 45.0)  # default 2
        self.assertEqual(minor_to_major("4500", 99), 45.0)  # out-of-range falls back to 2
        self.assertIsNone(minor_to_major(None, 2))

    def test_money_round_half_up(self) -> None:
        self.assertEqual(money_round(1.005), 1.01)
        self.assertEqual(money_round("2.675"), 2.68)
        self.assertEqual(money_round(10.0, 3), 10.0)
        self.assertIsNone(money_round(None))
        self.assertIsNone(money_round(float("nan")))
        self.assertIsNone(money_round(True))


class TextAndAvailabilityTests(unittest.TestCase):
    def test_html_to_text_keeps_structure(self) -> None:
        html = "<p>Hello <strong>world</strong></p><ul><li>One</li><li>Two</li></ul><script>alert(1)</script>"
        text = html_to_text(html)
        self.assertIn("Hello world", text)
        self.assertIn("One", text)
        self.assertIn("Two", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("<", text)
        self.assertEqual(html_to_text(""), "")
        self.assertEqual(html_to_text("Plain   text"), "Plain text")

    def test_availability_to_bool(self) -> None:
        self.assertEqual(availability_to_bool("https://schema.org/InStock"), (True, "in_stock"))
        self.assertEqual(availability_to_bool("http://schema.org/OutOfStock"), (False, "out_of_stock"))
        self.assertEqual(availability_to_bool("schema.org/BackOrder"), (True, "on_backorder"))
        self.assertEqual(availability_to_bool("SoldOut"), (False, "out_of_stock"))
        self.assertEqual(availability_to_bool("PreOrder"), (True, "in_stock"))
        self.assertEqual(availability_to_bool(None), (None, "unknown"))
        self.assertEqual(availability_to_bool(""), (None, "unknown"))
        self.assertEqual(availability_to_bool("something-else"), (None, "unknown"))

    def test_clean_helpers(self) -> None:
        self.assertEqual(clean_text("  A &amp; B \n\t C "), "A & B C")
        self.assertEqual(slugify("Café & Co. — 12oz"), "caf-and-co-12oz")
        self.assertEqual(dedupe_strings(["a", "A", " b ", "", None, "c"]), ["a", "b", "c"])
        self.assertEqual(safe_filename("../../etc/passwd", "fallback"), "etc-passwd")
        self.assertEqual(safe_filename("", "fallback"), "fallback")


if __name__ == "__main__":
    unittest.main()
