"""Tests for the HTML fallback crawler: sitemap parsing, URL filters and discovery."""

from __future__ import annotations

import unittest

from scraper.common import domain_from_url
from scraper.engines.context import JobContext
from scraper.engines.html_crawler import (
    _discover_from_links,
    _discover_from_sitemaps,
    _is_product_sitemap,
    _is_product_url,
    _is_secondary_product_sitemap,
    _sitemap_priority,
    discover_product_urls,
    parse_sitemap,
)
from tests.helpers import FakeStore


def make_ctx(base: str, platform: str = "woocommerce", **overrides):
    detection = {
        "input_url": base,
        "store_url": base,
        "domain": domain_from_url(base),
        "platform": platform,
        "platform_label": platform,
        "requested_platform": "auto",
        "confidence": "medium",
        "method": "html",
        "store_name": "Test Store",
        "currency": "",
        "estimated_products": None,
        "signals": {},
        "notes": [],
        "warnings": [],
    }
    options = {
        "max_products": 0,
        "delay": 0.0,
        "respect_robots": True,
        "fetch_variations": True,
        "include_out_of_stock": True,
    }
    options.update(overrides)
    logs: list[tuple[str, str]] = []
    ctx = JobContext(
        "test-job",
        options,
        detection,
        log_fn=lambda level, message: logs.append((level, message)),
        progress_fn=lambda payload: None,
        product_fn=lambda product: True,
        meta_fn=lambda **fields: None,
        cancel_check=lambda: False,
    )
    return ctx, logs


class SitemapParsingTests(unittest.TestCase):
    def test_sitemap_index(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc> https://shop.example/sitemap-posts.xml </loc><lastmod>2026-01-01</lastmod></sitemap>
          <sitemap><loc>https://shop.example/product-sitemap1.xml</loc></sitemap>
          <sitemap><loc>https://shop.example/product-sitemap1.xml</loc></sitemap>
          <sitemap><loc>javascript:alert(1)</loc></sitemap>
        </sitemapindex>"""
        parsed = parse_sitemap(xml)
        self.assertEqual(parsed["type"], "index")
        self.assertEqual(
            parsed["locs"],
            ["https://shop.example/sitemap-posts.xml", "https://shop.example/product-sitemap1.xml"],
        )

    def test_urlset_with_hreflang_and_unusual_namespaces(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">
          <url>
            <loc>https://shop.example/product/box/</loc>
            <xhtml:link rel="alternate" hreflang="de" href="https://shop.example/de/product/box/"/>
            <xhtml:link rel="alternate" hreflang="fr" href="https://shop.example/fr/product/box/"/>
          </url>
          <url><loc>https://shop.example/product/bag/</loc></url>
        </urlset>"""
        parsed = parse_sitemap(xml)
        self.assertEqual(parsed["type"], "urlset")
        self.assertEqual(parsed["locs"], ["https://shop.example/product/box/", "https://shop.example/product/bag/"])

    def test_namespace_prefixed_root(self) -> None:
        xml = '<sm:sitemapindex xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9"><sm:sitemap><sm:loc>https://shop.example/a.xml</sm:loc></sm:sitemap></sm:sitemapindex>'
        self.assertEqual(parse_sitemap(xml), {"type": "index", "locs": ["https://shop.example/a.xml"]})

    def test_garbage_and_empty_inputs(self) -> None:
        for raw in ("", "   ", "not xml at all", "<html><body>hi</body></html>", "<urlset></urlset>"):
            with self.subTest(raw=raw):
                parsed = parse_sitemap(raw)
                self.assertEqual(parsed["locs"], [])

    def test_entities_are_not_expanded(self) -> None:
        evil = (
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///c:/windows/win.ini">]>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://shop.example/product/&xxe;</loc></url></urlset>'
        )
        parsed = parse_sitemap(evil)
        joined = " ".join(parsed["locs"])
        self.assertNotIn("[extensions]", joined)
        self.assertNotIn("for 16-bit app support", joined)


class SitemapClassificationTests(unittest.TestCase):
    def test_product_sitemap_detection(self) -> None:
        for url in (
            "https://shop.example/product-sitemap.xml",
            "https://shop.example/product-sitemap1.xml",
            "https://shop.example/product_sitemap.xml",
            "https://shop.example/wp-sitemap-posts-product-1.xml",
            "https://shop.example/sitemap_products_1.xml",
        ):
            with self.subTest(url=url):
                self.assertTrue(_is_product_sitemap(url))
        for url in (
            "https://shop.example/post-sitemap.xml",
            "https://shop.example/page-sitemap.xml",
            "https://shop.example/product-category-sitemap.xml",
            "https://shop.example/wp-sitemap-posts-post-1.xml",
            "https://shop.example/product_updates.xml",
            "https://shop.example/sitemap_index.xml",
        ):
            with self.subTest(url=url):
                self.assertFalse(_is_product_sitemap(url))

    def test_secondary_and_priority(self) -> None:
        self.assertTrue(_is_secondary_product_sitemap("https://shop.example/shop-sitemap.xml"))
        self.assertTrue(_is_secondary_product_sitemap("https://shop.example/products-sitemap.xml"))
        self.assertFalse(_is_secondary_product_sitemap("https://shop.example/post-sitemap.xml"))
        self.assertLess(
            _sitemap_priority("https://shop.example/product-sitemap.xml", "woocommerce"),
            _sitemap_priority("https://shop.example/shop-sitemap.xml", "woocommerce"),
        )
        self.assertLess(
            _sitemap_priority("https://shop.example/shop-sitemap.xml", "woocommerce"),
            _sitemap_priority("https://shop.example/post-sitemap.xml", "woocommerce"),
        )


class ProductUrlFilterTests(unittest.TestCase):
    def test_woocommerce_mode(self) -> None:
        woo = "woocommerce"
        self.assertTrue(_is_product_url("https://shop.example/product/red-bag/", woo, False))
        self.assertTrue(_is_product_url("https://shop.example/product/red-bag", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/product/", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/product-category/bags/", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/shop/", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/cart/", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/my-account/", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/wp-json/wc/store/v1/products", woo, False))
        self.assertFalse(_is_product_url("https://shop.example/product-tag/sale/", woo, False))

    def test_shopify_mode(self) -> None:
        shop = "shopify"
        self.assertTrue(_is_product_url("https://shop.example/products/trail-pack", shop, False))
        self.assertTrue(_is_product_url("https://shop.example/collections/all/products/trail-pack", shop, False))
        self.assertFalse(_is_product_url("https://shop.example/products", shop, False))
        self.assertFalse(_is_product_url("https://shop.example/collections/all", shop, False))
        self.assertFalse(_is_product_url("https://shop.example/products.json", shop, False))
        self.assertFalse(_is_product_url("https://shop.example/products/trail-pack.json", shop, False))
        self.assertFalse(_is_product_url("https://shop.example/cart", shop, False))

    def test_generic_mode(self) -> None:
        generic = "generic"
        self.assertTrue(_is_product_url("https://shop.example/products/willow-lamp", generic, False))
        self.assertTrue(_is_product_url("https://shop.example/p/ember-candle", generic, False))
        self.assertTrue(_is_product_url("https://shop.example/item/42/", generic, False))
        self.assertTrue(_is_product_url("https://shop.example/dp/B0ABC123", generic, False))
        self.assertTrue(_is_product_url("https://shop.example/product/red-bag/", generic, False))
        self.assertFalse(_is_product_url("https://shop.example/about", generic, False))
        self.assertFalse(_is_product_url("https://shop.example/products", generic, False))
        self.assertFalse(_is_product_url("https://shop.example/collections/all", generic, False))
        for bad in (
            "https://shop.example/",
            "https://shop.example",
            "ftp://shop.example/products/x",
            "https://shop.example/products/manual.pdf",
            "https://shop.example/wp-content/uploads/x.jpg",
            "https://shop.example/blogs/news/post",
            "https://shop.example/product/",  # no handle
        ):
            with self.subTest(bad=bad):
                self.assertFalse(_is_product_url(bad, generic, False))

    def test_product_sitemap_trusts_urls_but_drops_listings(self) -> None:
        self.assertTrue(_is_product_url("https://shop.example/red-bag/", "woocommerce", True))
        self.assertTrue(_is_product_url("https://shop.example/product/red-bag/", "woocommerce", True))
        self.assertTrue(_is_product_url("https://shop.example/products/trail-pack", "shopify", True))
        for listing in (
            "https://shop.example/shop/",
            "https://shop.example/shop",
            "https://shop.example/store/",
            "https://shop.example/collections/all",
            "https://shop.example/collections/all/",
            "https://shop.example/shop/page/2/",
            "https://shop.example/shop/category/boxes/",
            "https://shop.example/shop/brand/acme/",
            "https://shop.example/collections/all/page/3/",
            "https://shop.example/product-category/boxes/",
            "https://shop.example/cart/",
            "https://shop.example/",
        ):
            with self.subTest(listing=listing):
                self.assertFalse(_is_product_url(listing, "woocommerce", True))


class SitemapDiscoveryTests(unittest.TestCase):
    def test_product_sitemap_preferred_and_listing_pages_excluded(self) -> None:
        routes: dict[str, tuple[int, dict[str, str], str]] = {}
        holder: dict[str, FakeStore] = {}

        def route(method: str, path: str, query: dict[str, list[str]], body: bytes):
            if path in routes:
                return routes[path]
            return 404, {"Content-Type": "text/html"}, "<html><body>not found</body></html>"

        def urlset(paths: list[str]) -> str:
            base = holder["store"].base
            items = "".join(f"<url><loc>{base}{p}</loc></url>" for p in paths)
            return '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + items + "</urlset>"

        with FakeStore(route) as store:
            holder["store"] = store
            base = store.base
            routes["/robots.txt"] = (
                200,
                {"Content-Type": "text/plain"},
                f"User-agent: *\nDisallow: /cart/\nSitemap: {base}/sitemap_index.xml\n",
            )
            routes["/sitemap_index.xml"] = (
                200,
                {"Content-Type": "application/xml"},
                '<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<sitemap><loc>{base}/post-sitemap.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/page-sitemap.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/blog-posts-sitemap.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/product-sitemap.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/product-category-sitemap.xml</loc></sitemap>"
                "</sitemapindex>",
            )
            routes["/product-sitemap.xml"] = (
                200,
                {"Content-Type": "application/xml"},
                urlset(
                    [
                        "/shop/",
                        "/product/alpha/",
                        "/product/beta/",
                        "/product-category/boxes/",
                        "/shop/page/2/",
                        "/product/gamma/",
                        "/product/delta/",
                        "/product/epsilon/",
                        "/product/alpha/",  # duplicate
                    ]
                ),
            )

            ctx, logs = make_ctx(base, "woocommerce", max_products=2)
            try:
                urls = _discover_from_sitemaps(ctx, "woocommerce", limit_needed=4)
            finally:
                ctx.close()

            self.assertEqual(
                urls,
                [base + "/product/alpha/", base + "/product/beta/", base + "/product/gamma/", base + "/product/delta/"],
            )
            requested = store.requested_paths()
            self.assertIn("/robots.txt", requested)
            self.assertIn("/sitemap_index.xml", requested)
            self.assertIn("/product-sitemap.xml", requested)
            # Blog / page / taxonomy sitemaps are never fetched.
            for unwanted in ("/post-sitemap.xml", "/page-sitemap.xml", "/blog-posts-sitemap.xml", "/product-category-sitemap.xml"):
                self.assertNotIn(unwanted, requested)
            # The limit was reached before exhausting the sitemap queue.
            self.assertNotIn("/sitemap.xml", requested)

    def test_robots_disallows_sitemap(self) -> None:
        def route(method: str, path: str, query: dict[str, list[str]], body: bytes):
            if path == "/robots.txt":
                return 200, {"Content-Type": "text/plain"}, "User-agent: *\nDisallow: /sitemap.xml\n"
            if path == "/sitemap.xml":
                return 200, {"Content-Type": "application/xml"}, "<urlset><url><loc>https://x.example/product/a/</loc></url></urlset>"
            return 404, {"Content-Type": "text/plain"}, "404"

        with FakeStore(route) as store:
            ctx, _ = make_ctx(store.base, "woocommerce")
            try:
                urls = _discover_from_sitemaps(ctx, "woocommerce", limit_needed=10)
            finally:
                ctx.close()
            self.assertEqual(urls, [])
            self.assertNotIn("/sitemap.xml", store.requested_paths())


class LinkDiscoveryTests(unittest.TestCase):
    def test_homepage_and_listing_pages(self) -> None:
        routes: dict[str, tuple[int, dict[str, str], str]] = {}
        html_headers = {"Content-Type": "text/html; charset=utf-8"}

        def route(method: str, path: str, query: dict[str, list[str]], body: bytes):
            if path in routes:
                return routes[path]
            return 404, html_headers, "<html><body>Not found</body></html>"

        def page(links: list[str], title: str = "Page") -> str:
            anchors = "".join(f'<a href="{href}">link</a>' for href in links)
            return f"<!doctype html><html><head><title>{title}</title></head><body>{anchors}</body></html>"

        with FakeStore(route) as store:
            base = store.base
            routes["/robots.txt"] = (200, {"Content-Type": "text/plain"}, "User-agent: *\nAllow: /\n")
            routes["/"] = (
                200,
                html_headers,
                page(
                    [
                        "/product/alpha/",
                        "/product/beta/",
                        "/product/alpha/",  # duplicate link
                        "/product-category/boxes/",
                        "/collections/all",  # not a Woo listing candidate
                        "/cart/",
                        "/checkout/",
                        "#top",
                        "mailto:hello@shop.example",
                        "javascript:void(0)",
                        "https://other.example/product/foreign/",
                        "/product/alpha/#reviews",
                    ]
                ),
            )
            routes["/shop/"] = (200, html_headers, page(["/product/gamma/", "/product/alpha/"]))
            routes["/product-category/boxes/"] = (200, html_headers, page(["/product/delta/", "/product/gamma/"]))

            ctx, logs = make_ctx(base, "woocommerce")
            try:
                urls = _discover_from_links(ctx, "woocommerce", limit_needed=100)
            finally:
                ctx.close()
            self.assertEqual(
                urls,
                [
                    base + "/product/alpha/",
                    base + "/product/beta/",
                    base + "/product/gamma/",
                    base + "/product/delta/",
                ],
            )

    def test_discover_falls_back_to_links_with_warning(self) -> None:
        html_headers = {"Content-Type": "text/html; charset=utf-8"}

        def route(method: str, path: str, query: dict[str, list[str]], body: bytes):
            if path == "/robots.txt":
                return 200, {"Content-Type": "text/plain"}, "User-agent: *\nAllow: /\n"
            if path == "/":
                return 200, html_headers, '<!doctype html><html><body><a href="/product/only-one/">One</a></body></html>'
            return 404, html_headers, "<html><body>missing</body></html>"

        with FakeStore(route) as store:
            ctx, logs = make_ctx(store.base, "woocommerce")
            try:
                urls, source = discover_product_urls(ctx, "woocommerce", 10)
            finally:
                ctx.close()
            self.assertEqual(source, "links")
            self.assertEqual(urls, [store.base + "/product/only-one/"])
            self.assertTrue(any(level == "warn" and "sitemap" in message.lower() for level, message in logs))


if __name__ == "__main__":
    unittest.main()
