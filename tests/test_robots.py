"""Tests for the wildcard-aware robots.txt parser."""

from __future__ import annotations

import unittest

from scraper.robots import RobotsRules, RobotsUnavailable

ROBOTS = """
# comment line
User-agent: Googlebot
Disallow: /nothing

User-agent: *
Disallow: /wp-admin/
Allow: /wp-admin/admin-ajax.php
Disallow: /*add-to-cart=*
Disallow: /*?*
Disallow: /private
Allow: /private/public
Crawl-delay: 2.5
Sitemap: https://shop.example/sitemap_index.xml
Sitemap: https://shop.example/product-sitemap.xml

User-agent: CartographBot
Disallow: /secret
"""


class RobotsRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = RobotsRules(ROBOTS, "CartographBot")

    def test_specific_agent_group_wins(self) -> None:
        # CartographBot has its own group, so the "*" rules do not apply to it.
        self.assertFalse(self.rules.is_allowed("https://shop.example/secret/page"))
        self.assertTrue(self.rules.is_allowed("https://shop.example/wp-admin/"))
        self.assertTrue(self.rules.is_allowed("https://shop.example/product/box/?add-to-cart=1"))
        self.assertIsNone(self.rules.crawl_delay)

    def test_wildcard_group(self) -> None:
        rules = RobotsRules(ROBOTS, "SomeOtherBot")

        # Query strings are blocked by /*?* — this is what blocks the Woo Store API.
        self.assertFalse(rules.is_allowed("https://shop.example/wp-json/wc/store/v1/products?per_page=1"))
        self.assertTrue(rules.is_allowed("https://shop.example/wp-json/wc/store/v1/products"))
        self.assertFalse(rules.is_allowed("https://shop.example/product/box/?add-to-cart=1"))

        # Longest match wins; Allow beats Disallow on equal length.
        self.assertFalse(rules.is_allowed("https://shop.example/private/notes"))
        self.assertTrue(rules.is_allowed("https://shop.example/private/public/page"))
        self.assertTrue(rules.is_allowed("https://shop.example/wp-admin/admin-ajax.php"))
        self.assertFalse(rules.is_allowed("https://shop.example/wp-admin/options.php"))
        self.assertTrue(rules.is_allowed("https://shop.example/product/red-bag/"))

    def test_crawl_delay_and_sitemaps(self) -> None:
        rules = RobotsRules(ROBOTS, "SomeOtherBot")
        self.assertEqual(rules.crawl_delay, 2.5)
        self.assertEqual(
            rules.sitemaps,
            ["https://shop.example/sitemap_index.xml", "https://shop.example/product-sitemap.xml"],
        )

    def test_wildcards_dollar_and_ties(self) -> None:
        text = "\n".join(
            [
                "User-agent: *",
                "Disallow: /*.pdf$",
                "Disallow: /search",
                "Allow: /search",
                "Disallow: /tmp/*/cache",
            ]
        )
        rules = RobotsRules(text, "CartographBot")
        self.assertFalse(rules.is_allowed("https://example.com/manual.pdf"))
        self.assertTrue(rules.is_allowed("https://example.com/manual.pdf?download=1"))
        self.assertTrue(rules.is_allowed("https://example.com/search?q=1"))  # Allow wins the tie
        self.assertFalse(rules.is_allowed("https://example.com/tmp/a/b/cache/file"))

    def test_empty_disallow_allows_everything(self) -> None:
        rules = RobotsRules("User-agent: *\nDisallow:\n", "CartographBot")
        self.assertTrue(rules.is_allowed("https://example.com/anything"))

    def test_no_matching_group_allows(self) -> None:
        rules = RobotsRules("User-agent: OtherBot\nDisallow: /\n", "CartographBot")
        self.assertTrue(rules.is_allowed("https://example.com/anything"))

    def test_unavailable_rules_allow_everything(self) -> None:
        rules = RobotsUnavailable("CartographBot")
        self.assertTrue(rules.is_allowed("https://example.com/anything"))
        self.assertEqual(rules.sitemaps, [])
        self.assertIsNone(rules.crawl_delay)

    def test_agent_matching_uses_product_token(self) -> None:
        text = "User-agent: cartographbot/1.2\nDisallow: /nope\n"
        rules = RobotsRules(text, "CartographBot")
        self.assertFalse(rules.is_allowed("https://example.com/nope"))


if __name__ == "__main__":
    unittest.main()
