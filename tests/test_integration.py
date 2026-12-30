"""End-to-end tests: Flask API + background jobs against fake local storefronts.

Each fake storefront is a threaded HTTP server on an ephemeral 127.0.0.1 port
(see ``tests.helpers.FakeStore``). Jobs run in the real ThreadPoolExecutor and
are polled through the public HTTP API, exactly like the browser SPA does.
"""

from __future__ import annotations

import copy
import csv
import html as html_lib
import io
import json
import logging
import math
import shutil
import tempfile
import unittest
from unittest import mock

from openpyxl import load_workbook

from tests.helpers import FakeStore, html_page, jsonld_script, wait_for
from tests.test_shopify import MUG, TRAIL_PACK
from tests.test_woo import PARSED_VARIATIONS, store_api_product

# ``tests.helpers`` points CARTOGRAPH_DATA_DIR at a temp folder on import, so the
# module-level ``app`` built below never touches the real ./data directory.
import app as app_module

# Keep the per-request HTTP noise out of the test output.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TERMINAL = ("completed", "failed", "cancelled")
HTML_HEADERS = {"Content-Type": "text/html; charset=utf-8"}
TEXT_HEADERS = {"Content-Type": "text/plain; charset=utf-8"}


# --------------------------------------------------------------------------- fake Shopify
def _placeholder_image(name: str) -> bytes:
    """A small deterministic SVG served for ``/img/*`` requests in the fake stores.

    Only used when fake sites are driven from a real browser, so product imagery
    renders without reaching the internet.
    """
    import hashlib

    digest = hashlib.md5(name.encode("utf-8")).digest()
    hue = digest[0] * 360 // 255
    hue2 = (hue + 38) % 360
    label = name.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("-", " ")[:14]
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 800 800">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="hsl({hue},38%,78%)"/>'
        f'<stop offset="1" stop-color="hsl({hue2},42%,52%)"/></linearGradient></defs>'
        '<rect width="800" height="800" fill="url(#g)"/>'
        '<circle cx="400" cy="350" r="190" fill="rgba(255,255,255,.28)"/>'
        f'<text x="400" y="380" text-anchor="middle" font-family="Georgia,serif" font-size="150" fill="rgba(20,35,28,.72)">{html_lib.escape(label[:1].upper())}</text>'
        f'<text x="400" y="660" text-anchor="middle" font-family="Georgia,serif" font-size="34" fill="rgba(20,35,28,.62)">{html_lib.escape(label)}</text>'
        "</svg>"
    )
    return svg.encode("utf-8")


SVG_HEADERS = {"Content-Type": "image/svg+xml; charset=utf-8", "Cache-Control": "public, max-age=3600"}


def shopify_products() -> list[dict]:
    stove = {
        "id": 1003,
        "title": "Camp Stove",
        "handle": "camp-stove",
        "body_html": "<p>Compact <em>canister</em> stove.</p>",
        "vendor": "Pine & Peak",
        "product_type": "Camp Kitchen",
        "tags": "cooking, stove",
        "options": [{"name": "Title", "position": 1, "values": ["Default Title"]}],
        "variants": [
            {
                "id": 10031, "title": "Default Title", "option1": "Default Title", "option2": None, "option3": None,
                "sku": "CS-1", "price": "89.00", "compare_at_price": None, "available": True, "grams": 380,
                "position": 1, "barcode": None, "featured_image": None,
            }
        ],
        "images": [],
    }
    return [copy.deepcopy(TRAIL_PACK), copy.deepcopy(MUG), stove]


class ShopifySite:
    """Fake Shopify storefront: landing page + products.json + meta.json (+ robots.txt)."""

    def __init__(self, products: list[dict] | None = None, localize_images: bool = False) -> None:
        self.products = shopify_products() if products is None else products
        self.store = FakeStore(self._handle)
        if localize_images:
            # Point Shopify CDN image URLs at this fake store so a real browser
            # can render them without internet access (used by manual UI checks).
            for product in self.products:
                handle = product.get("handle") or product.get("id")
                seen: dict[str, str] = {}
                for image in product.get("images") or []:
                    src = image.get("src")
                    if not src:
                        continue
                    # Keep duplicate references pointing at the same local file so
                    # the engine's de-duplication behaves exactly as in production.
                    if src not in seen:
                        seen[src] = f"{self.store.base}/img/{handle}-{len(seen) + 1}.svg"
                    image["src"] = seen[src]

    def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
        if path.startswith("/img/"):
            return 200, SVG_HEADERS, _placeholder_image(path)
        if path == "/robots.txt":
            return 200, TEXT_HEADERS, "User-agent: *\nDisallow: /admin\nAllow: /\n"
        if path == "/":
            landing = html_page(
                "Pine & Peak | Outdoor gear",
                '<header id="shopify-section-header"><a href="/collections/all">Shop all</a></header>',
                head=(
                    '<meta property="og:site_name" content="Pine & Peak">'
                    '<script src="https://cdn.shopify.com/s/files/1/0001/t/1/assets/theme.js"></script>'
                ),
            )
            return 200, HTML_HEADERS, landing
        if path == "/products.json":
            limit = int((query.get("limit") or ["250"])[0])
            page = int((query.get("page") or ["1"])[0])
            start = (page - 1) * limit
            return 200, {}, {"products": self.products[start : start + limit]}
        if path == "/meta.json":
            return 200, {}, {
                "id": 1,
                "name": "Pine & Peak",
                "currency": "USD",
                "published_products_count": len(self.products),
                "money_format": "${{amount}}",
            }
        return 404, HTML_HEADERS, "<html><body>Not found</body></html>"


# --------------------------------------------------------------------------- fake WooCommerce
def woo_variations(base: str) -> list[dict]:
    variations = copy.deepcopy(PARSED_VARIATIONS)
    image = base + "/img/carafe-large.jpg"
    variations[0]["image"] = {"full_src": image, "src": image}
    return variations


def woo_api_products(base: str) -> list[dict]:
    carafe = store_api_product()
    carafe["permalink"] = base + "/product/glazed-carafe/"
    carafe["images"] = [
        {"id": 9, "src": base + "/img/carafe.jpg", "alt": "", "name": "carafe"},
        {"id": 10, "src": base + "/img/carafe-2.jpg", "alt": "Carafe close-up", "name": "carafe-2"},
    ]
    bowl = {
        "id": 502,
        "name": "Ash Serving Bowl",
        "slug": "ash-serving-bowl",
        "permalink": base + "/product/ash-serving-bowl/",
        "type": "simple",
        "sku": "BOWL-ASH",
        "global_unique_id": "0012345678905",
        "description": "<p>Wheel-thrown serving bowl.</p>",
        "short_description": "<p>Food-safe glaze.</p>",
        "prices": {
            "price": "3200", "regular_price": "3800", "sale_price": "3200",
            "currency_code": "USD", "currency_minor_unit": 2,
        },
        "on_sale": True,
        "is_in_stock": True,
        "is_on_backorder": False,
        "stock_quantity": 4,
        "average_rating": "4.80",
        "review_count": 5,
        "total_sales": 14,
        "weight": "",
        "dimensions": {"length": "", "width": "", "height": ""},
        "categories": [{"id": 1, "name": "Tableware", "slug": "tableware"}],
        "tags": [],
        "brands": [],
        "images": [],
        "attributes": [],
        "variations": [],
        "date_created": "2026-02-01T08:00:00",
        "date_modified": "2026-02-02T08:00:00",
        "featured": False,
    }
    tray = {
        "id": 503,
        "name": "Sold Out Tray",
        "slug": "sold-out-tray",
        "permalink": base + "/product/sold-out-tray/",
        "type": "simple",
        "sku": "TRAY-OOS",
        "description": "<p>Currently unavailable.</p>",
        "short_description": "",
        "prices": {
            "price": "2000", "regular_price": "2000", "sale_price": "2000",
            "currency_code": "USD", "currency_minor_unit": 2,
        },
        "on_sale": False,
        "is_in_stock": False,
        "is_on_backorder": False,
        "stock_quantity": 0,
        "total_sales": 0,
        "categories": [],
        "tags": [],
        "brands": [],
        "images": [],
        "attributes": [],
        "variations": [],
    }
    return [carafe, bowl, tray]


def woo_catalog_page(
    *,
    pid: int,
    title: str,
    price_markup: str,
    sku: str,
    offer: dict,
    stock_class: str = "in-stock",
    stock_text: str = "In stock",
    short_description: str = "",
    description: str = "",
    attributes: tuple[tuple[str, str], ...] = (),
    categories: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    gallery: tuple[str, ...] = (),
    variations: list[dict] | None = None,
) -> str:
    """Render a single-product WooCommerce page (markup + JSON-LD) for the HTML crawler."""
    gallery_html = ""
    if gallery:
        gallery_html = (
            '<div class="woocommerce-product-gallery"><div class="woocommerce-product-gallery__wrapper">'
            + "".join(
                f'<a class="woocommerce-product-gallery__image" href="{src}">'
                f'<img src="{src.replace(".jpg", "-thumb.jpg")}" data-large_image="{src}" alt="{title}"></a>'
                for src in gallery
            )
            + "</div></div>"
        )
    variations_html = ""
    if variations is not None:
        variations_html = (
            '<form class="variations_form cart" data-product_variations="'
            + html_lib.escape(json.dumps(variations), quote=True)
            + '"></form>'
        )
    attributes_html = ""
    if attributes:
        attributes_html = (
            '<table class="woocommerce-product-attributes shop_attributes">'
            + "".join(
                f'<tr class="woocommerce-product-attributes-item"><th>{name}</th><td>{value}</td></tr>'
                for name, value in attributes
            )
            + "</table>"
        )
    categories_html = ""
    if categories:
        categories_html = '<span class="posted_in">Category: ' + ", ".join(
            f'<a href="/product-category/{name.lower()}/">{name}</a>' for name in categories
        ) + "</span>"
    tags_html = ""
    if tags:
        tags_html = '<span class="tagged_as">Tag: ' + ", ".join(
            f'<a href="/product-tag/{name.lower()}/">{name}</a>' for name in tags
        ) + "</span>"
    short_html = (
        f'<div class="woocommerce-product-details__short-description"><p>{short_description}</p></div>'
        if short_description
        else ""
    )
    description_html = (
        f'<div class="woocommerce-tabs"><div id="tab-description" class="woocommerce-Tabs-panel">'
        f"<h2>Description</h2>{description}</div></div>"
        if description
        else ""
    )
    node = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": title + " - Kiln & Co",
        "sku": sku,
        "brand": {"@type": "Brand", "name": "Kiln & Co"},
        "offers": offer,
    }
    body = (
        f'<div id="product-{pid}" class="product type-product post-{pid}">'
        + gallery_html
        + '<div class="summary entry-summary">'
        + f'<h1 class="product_title entry-title">{title}</h1>'
        + f'<p class="price">{price_markup}</p>'
        + short_html
        + f'<p class="stock {stock_class}">{stock_text}</p>'
        + variations_html
        + "</div>"
        + description_html
        + attributes_html
        + f'<span class="sku">{sku}</span>'
        + categories_html
        + tags_html
        + "</div>"
        + jsonld_script(node)
    )
    return html_page(
        f"{title} - Kiln & Co",
        body,
        head='<meta property="og:type" content="product">',
        body_attrs=f'class="product-template-default single single-product postid-{pid} woocommerce woocommerce-page"',
    )


class WooSite:
    """Fake WooCommerce store: Store API + sitemaps + single-product HTML pages.

    With ``block_wp_json=True`` robots.txt disallows /wp-json/ and query strings
    (like several real stores), forcing the HTML sitemap crawler unless robots
    checking is turned off.
    """

    def __init__(self, block_wp_json: bool = False) -> None:
        self.block_wp_json = block_wp_json
        self.products: list[dict] = []
        self.store = FakeStore(self._handle)

    def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
        base = self.store.base
        if not self.products:
            self.products = woo_api_products(base)

        if path.startswith("/img/"):
            return 200, SVG_HEADERS, _placeholder_image(path)

        if path == "/robots.txt":
            lines = [
                "User-agent: *",
                "Disallow: /wp-admin/",
                "Allow: /wp-admin/admin-ajax.php",
                "Sitemap: " + base + "/wp-sitemap.xml",
            ]
            if self.block_wp_json:
                lines += ["Disallow: /wp-json/", "Disallow: /*?*"]
            return 200, TEXT_HEADERS, "\n".join(lines) + "\n"

        if path == "/":
            landing = html_page(
                "Kiln & Co — Handmade stoneware",
                '<div class="woocommerce-product-gallery"></div><a href="/shop/">Shop</a>',
                head=(
                    '<meta property="og:site_name" content="Kiln & Co">'
                    '<link rel="stylesheet" href="/wp-content/plugins/woocommerce/assets/css/woocommerce.css">'
                ),
            )
            return 200, HTML_HEADERS, landing

        if path == "/shop/":
            archive = html_page(
                "Shop - Kiln & Co",
                '<h1 class="page-title">Shop</h1><ul class="products"><li class="product type-product">'
                '<h2>Glazed Carafe</h2><span class="price"><span class="amount">$45.00</span></span></li></ul>',
                body_attrs='class="archive post-type-archive post-type-archive-product woocommerce-shop woocommerce woocommerce-page"',
            )
            return 200, HTML_HEADERS, archive

        if path == "/wp-json/wc/store/v1/products":
            per_page = int((query.get("per_page") or ["10"])[0])
            page = int((query.get("page") or ["1"])[0])
            total = len(self.products)
            pages = max(1, math.ceil(total / per_page))
            start = (page - 1) * per_page
            headers = {"X-WP-Total": str(total), "X-WP-TotalPages": str(pages)}
            return 200, headers, self.products[start : start + per_page]

        if path == "/wp-sitemap.xml":
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<sitemap><loc>{base}/wp-sitemap-posts-page-1.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/wp-sitemap-posts-post-1.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/wp-sitemap-posts-product-1.xml</loc></sitemap>"
                f"<sitemap><loc>{base}/wp-sitemap-taxonomies-product_cat-1.xml</loc></sitemap>"
                "</sitemapindex>"
            )
            return 200, {"Content-Type": "application/xml"}, xml

        if path == "/wp-sitemap-posts-product-1.xml":
            locs = [
                base + "/shop/",  # WooCommerce sometimes lists the shop page in the product sitemap
                base + "/product/glazed-carafe/",
                base + "/product/ash-serving-bowl/",
                base + "/product-category/tableware/",
                base + "/product/sold-out-tray/",
                base + "/product-tag/handmade/",
            ]
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
                + "</urlset>"
            )
            return 200, {"Content-Type": "application/xml"}, xml

        if path == "/product/glazed-carafe/":
            variations = woo_variations(base)
            page = woo_catalog_page(
                pid=501,
                title="Glazed Carafe",
                price_markup=(
                    '<del aria-hidden="true"><span class="woocommerce-Price-amount amount">$58.00</span></del> '
                    '<ins aria-hidden="true"><span class="woocommerce-Price-amount amount">$52.00</span></ins>'
                ),
                sku="CAR",
                offer={
                    "@type": "AggregateOffer", "lowPrice": "45.00", "highPrice": "52.00",
                    "priceCurrency": "USD", "availability": "https://schema.org/InStock",
                },
                short_description="Small-batch <strong>stoneware</strong>.",
                description="<p>Hand-thrown carafe with a <em>glossy</em> glaze.</p><ul><li>Dishwasher safe</li></ul>",
                attributes=(("Size", "Large, Small"), ("Glaze", "Ash, Ocean")),
                categories=("Tableware",),
                tags=("Handmade",),
                gallery=(base + "/img/carafe.jpg", base + "/img/carafe-2.jpg"),
                variations=variations,
            )
            return 200, HTML_HEADERS, page

        if path == "/product/ash-serving-bowl/":
            page = woo_catalog_page(
                pid=502,
                title="Ash Serving Bowl",
                price_markup=(
                    '<del aria-hidden="true"><span class="woocommerce-Price-amount amount">$38.00</span></del> '
                    '<ins aria-hidden="true"><span class="woocommerce-Price-amount amount">$32.00</span></ins>'
                ),
                sku="BOWL-ASH",
                offer={
                    "@type": "Offer", "price": "32.00", "priceCurrency": "USD",
                    "availability": "https://schema.org/InStock",
                },
                short_description="Food-safe glaze.",
                description="<p>Wheel-thrown serving bowl.</p>",
                categories=("Tableware",),
            )
            return 200, HTML_HEADERS, page

        if path == "/product/sold-out-tray/":
            page = woo_catalog_page(
                pid=503,
                title="Sold Out Tray",
                price_markup='<span class="woocommerce-Price-amount amount">$20.00</span>',
                sku="TRAY-OOS",
                offer={
                    "@type": "Offer", "price": "20.00", "priceCurrency": "USD",
                    "availability": "https://schema.org/OutOfStock",
                },
                stock_class="out-of-stock",
                stock_text="Out of stock",
                description="<p>Currently unavailable.</p>",
            )
            return 200, HTML_HEADERS, page

        return 404, HTML_HEADERS, "<html><body>Not found</body></html>"


# --------------------------------------------------------------------------- fake generic store
LAMP_LD = {
    "@context": "https://schema.org",
    "@type": "Product",
    "name": "Willow Lamp",
    "description": "Warm oak lamp with a linen shade.",
    "sku": "WL-01",
    "brand": {"@type": "Brand", "name": "Willow Home"},
    "category": "Lighting > Lamps",
    "image": ["/img/lamp.jpg"],
    "offers": {"@type": "Offer", "price": "89.00", "priceCurrency": "EUR", "availability": "https://schema.org/InStock"},
}
CUSHION_LD = {
    "@context": "https://schema.org",
    "@type": "Product",
    "name": "Linen Cushion",
    "description": "Stonewashed linen cover.",
    "sku": "LC-02",
    "offers": {
        "@type": "AggregateOffer",
        "lowPrice": "10.00",
        "highPrice": "25.50",
        "priceCurrency": "EUR",
        "availability": "https://schema.org/OutOfStock",
    },
}


class GenericSite:
    """Fake no-framework storefront exposing only JSON-LD on product pages."""

    def __init__(self) -> None:
        self.store = FakeStore(self._handle)

    def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
        base = self.store.base
        if path.startswith("/img/"):
            return 200, SVG_HEADERS, _placeholder_image(path)
        if path == "/robots.txt":
            return 200, TEXT_HEADERS, f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n"
        if path == "/":
            landing = html_page(
                "Willow Home — Considered objects",
                '<header><a href="/products/willow-lamp">Willow Lamp</a></header>',
                head='<meta property="og:site_name" content="Willow Home">',
            )
            return 200, HTML_HEADERS, landing
        if path == "/sitemap.xml":
            locs = [
                base + "/products/willow-lamp",
                base + "/products/linen-cushion",
                base + "/products/",
                base + "/about",
                base + "/cart/",
            ]
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
                + "</urlset>"
            )
            return 200, {"Content-Type": "application/xml"}, xml
        if path == "/products/willow-lamp":
            page = html_page(
                "Willow Lamp | Willow Home",
                "<h1>Willow Lamp</h1><p>Warm oak lamp with a linen shade.</p>" + jsonld_script(LAMP_LD),
            )
            return 200, HTML_HEADERS, page
        if path == "/products/linen-cushion":
            page = html_page(
                "Linen Cushion | Willow Home",
                "<h1>Linen Cushion</h1><p>Stonewashed linen cover.</p>" + jsonld_script(CUSHION_LD),
            )
            return 200, HTML_HEADERS, page
        if path == "/about":
            return 200, HTML_HEADERS, html_page("About", "<h1>About Willow Home</h1>")
        return 404, HTML_HEADERS, "<html><body>Not found</body></html>"


class RobotsSite:
    """A storefront whose robots.txt disallows everything for bots."""

    def __init__(self) -> None:
        self.store = FakeStore(self._handle)

    def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
        base = self.store.base
        if path == "/robots.txt":
            return 200, TEXT_HEADERS, "User-agent: *\nDisallow: /\n"
        if path == "/":
            landing = html_page(
                "Ember Goods",
                '<h1>Ember Goods</h1><a href="/product/ember-candle">Ember Candle</a>',
                head='<meta property="og:site_name" content="Ember Goods">',
            )
            return 200, HTML_HEADERS, landing
        if path == "/product/ember-candle":
            node = {
                "@context": "https://schema.org",
                "@type": "Product",
                "name": "Ember Candle",
                "description": "Cedar and smoke, hand-poured.",
                "sku": "CAN-3",
                "brand": {"@type": "Brand", "name": "Ember"},
                "offers": {"@type": "Offer", "price": "24.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"},
            }
            return 200, HTML_HEADERS, html_page(
                "Ember Candle | Ember Goods", "<h1>Ember Candle</h1><p>Cedar and smoke, hand-poured.</p>" + jsonld_script(node)
            )
        return 404, HTML_HEADERS, "<html><body>Not found</body></html>"


# --------------------------------------------------------------------------- test base
class AppTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cartograph-it-")
        self.flask_app = app_module.create_app(
            {"DATA_DIR": self.tmpdir, "RECOVER_STALE": False, "TESTING": True, "MAX_WORKERS": 3}
        )
        self.client = self.flask_app.test_client()
        self.manager = self.flask_app.extensions["manager"]
        self._stores: list[FakeStore] = []

    def tearDown(self) -> None:
        self.manager.shutdown(wait=True)
        for store in self._stores:
            store.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def track(self, store: FakeStore) -> FakeStore:
        self._stores.append(store)
        return store

    def post_job(self, payload: dict) -> dict:
        response = self.client.post("/api/jobs", json=payload)
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        return response.get_json()

    def wait_job(self, job_id: str, timeout: float = 25.0) -> dict:
        state: dict = {}

        def poll() -> bool:
            response = self.client.get(f"/api/jobs/{job_id}")
            self.assertEqual(response.status_code, 200)
            state["job"] = response.get_json()
            return state["job"]["status"] in TERMINAL

        self.assertTrue(wait_for(poll, timeout=timeout, interval=0.03), f"job did not finish: {state.get('job')}")
        return state["job"]

    def run_job(self, payload: dict) -> dict:
        created = self.post_job(payload)
        return self.wait_job(created["id"])

    def products(self, job_id: str, **params) -> dict:
        response = self.client.get(f"/api/jobs/{job_id}/products", query_string=params)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def product(self, job_id: str, product_id: str, status: int = 200):
        response = self.client.get(f"/api/jobs/{job_id}/products/{product_id}")
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json()

    def assert_json_error(self, response, status: int, code: str | None = None) -> dict:
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        self.assertEqual(response.mimetype, "application/json")
        data = response.get_json()
        self.assertIn("error", data)
        self.assertIn("code", data)
        self.assertIsInstance(data["error"], str)
        if code is not None:
            self.assertEqual(data["code"], code)
        return data


# --------------------------------------------------------------------------- static + basics
class AppBasicsTests(AppTestCase):
    def test_index_and_security_headers(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype.startswith("text/html"))
        html = response.get_data(as_text=True)
        self.assertIn("Cartograph", html)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-eval", csp)

        favicon = self.client.get("/favicon.ico")
        self.assertEqual(favicon.status_code, 200)
        self.assertIn("svg", favicon.mimetype)

        script = self.client.get("/static/js/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("javascript", script.mimetype)
        styles = self.client.get("/static/css/styles.css")
        self.assertEqual(styles.status_code, 200)
        self.assertIn("css", styles.mimetype)
        # Close the wrapped file responses so the test run stays warning-free.
        for response in (response, favicon, script, styles):
            response.close()

    def test_health_overview_and_unknown_routes(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json()["status"], "ok")
        self.assertEqual(health.headers["Cache-Control"], "no-store")

        overview = self.client.get("/api/overview").get_json()
        self.assertEqual(overview["total_jobs"], 0)
        self.assertEqual(overview["total_products"], 0)
        self.assertEqual(overview["active_jobs"], 0)
        self.assertIn("version", overview)

        self.assertEqual(self.client.get("/api/jobs").get_json(), {"jobs": []})

        self.assert_json_error(self.client.get("/api/does-not-exist"), 404, "http_error")
        self.assert_json_error(self.client.post("/api/health"), 405, "http_error")
        self.assert_json_error(self.client.get("/api/jobs/missing"), 404, "not_found")
        self.assert_json_error(self.client.post("/api/jobs/missing/cancel"), 404, "not_found")
        self.assert_json_error(self.client.post("/api/jobs/missing/rerun"), 404, "not_found")
        self.assert_json_error(self.client.delete("/api/jobs/missing"), 404, "not_found")
        self.assert_json_error(self.client.get("/api/jobs/missing/products"), 404, "not_found")
        self.assert_json_error(self.client.get("/api/jobs/missing/products/1"), 404, "not_found")
        self.assert_json_error(self.client.get("/api/jobs/missing/export"), 404, "not_found")

    def test_job_creation_validation(self) -> None:
        base = "http://127.0.0.1:9"
        bad_payloads = [
            {},
            {"url": ""},
            {"url": "not a url"},
            {"url": "ftp://example.com"},
            {"url": "https://example.com", "platform": "magento"},
            {"url": base, "max_products": -1},
            {"url": base, "max_products": 10001},
            {"url": base, "max_products": "lots"},
            {"url": base, "delay": -0.5},
            {"url": base, "delay": 31},
            {"url": base, "delay": "slow"},
            {"url": base, "user_agent": "x" * 301},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=str(payload)[:80]):
                response = self.client.post("/api/jobs", json=payload)
                data = self.assert_json_error(response, 400, "bad_request")
                self.assertTrue(data["error"])

        # Non-JSON body is treated as an empty payload -> missing URL.
        response = self.client.post("/api/jobs", data="url=https://example.com", content_type="text/plain")
        self.assert_json_error(response, 400, "bad_request")
        # Oversized request bodies are rejected by MAX_CONTENT_LENGTH.
        response = self.client.post("/api/jobs", data=b"{" + b" " * (65 * 1024) + b"}", content_type="application/json")
        self.assert_json_error(response, 413)

        # Nothing was created by any of the invalid requests.
        self.assertEqual(self.client.get("/api/overview").get_json()["total_jobs"], 0)

        detect_bad = self.client.post("/api/detect", json={"url": "nope"})
        self.assert_json_error(detect_bad, 400, "bad_request")
        detect_bad = self.client.post("/api/detect", json={"url": "https://example.com", "platform": "magento"})
        self.assert_json_error(detect_bad, 400, "bad_request")


# --------------------------------------------------------------------------- Shopify end-to-end
class ShopifyJobTests(AppTestCase):
    def test_detect_shopify(self) -> None:
        site = ShopifySite()
        self.track(site.store)
        response = self.client.post("/api/detect", json={"url": site.store.base})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        data = response.get_json()
        self.assertEqual(data["platform"], "shopify")
        self.assertEqual(data["method"], "products_json")
        self.assertEqual(data["confidence"], "high")
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["store_name"], "Pine & Peak")
        self.assertEqual(data["estimated_products"], 3)
        self.assertTrue(data["signals"]["shopify"])
        self.assertTrue(data["signals"]["landing_page_loaded"])
        self.assertEqual(data["requested_platform"], "auto")

    def test_full_shopify_job_lifecycle(self) -> None:
        site = ShopifySite()
        self.track(site.store)
        base = site.store.base

        created = self.post_job({"url": base, "platform": "auto", "delay": 0})
        job_id = created["id"]
        self.assertEqual(created["status"], "queued")
        self.assertEqual(created["url"], base)

        job = self.wait_job(job_id)
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertIsNone(job["error"])
        self.assertEqual(job["platform"], "shopify")
        self.assertEqual(job["platform_label"], "Shopify")
        self.assertEqual(job["method"], "products_json")
        self.assertEqual(job["store_name"], "Pine & Peak")
        self.assertEqual(job["currency"], "USD")
        self.assertEqual(job["product_count"], 3)
        self.assertEqual(job["progress"]["phase"], "done")
        self.assertEqual(job["progress"]["found"], 3)
        self.assertEqual(job["progress"]["percent"], 100.0)
        self.assertEqual(job["settings"]["delay"], 0)
        self.assertTrue(job["settings"]["respect_robots"])
        self.assertIsNotNone(job["started_at"])
        self.assertIsNotNone(job["finished_at"])

        stats = job["stats"]
        self.assertEqual(stats["products"], 3)
        self.assertEqual(stats["variants"], 5)
        self.assertEqual(stats["images"], 2)
        self.assertEqual(stats["in_stock"], 2)
        self.assertEqual(stats["out_of_stock"], 1)
        self.assertEqual(stats["unknown_stock"], 0)
        self.assertEqual(stats["on_sale"], 1)
        self.assertEqual(stats["with_variants"], 1)
        self.assertEqual(stats["avg_price"], 75.67)
        self.assertEqual(stats["min_price"], 18.0)
        self.assertEqual(stats["max_price"], 120.0)
        self.assertEqual(stats["currency"], "USD")
        self.assertEqual(stats["store_name"], "Pine & Peak")
        self.assertEqual(stats["platform"], "shopify")
        self.assertEqual(
            stats["categories"],
            [{"name": "Backpacks", "count": 1}, {"name": "Camp Kitchen", "count": 1}],
        )
        self.assertGreaterEqual(stats["duration_seconds"], 0)

        logs = job["logs"]
        self.assertGreaterEqual(len(logs), 5)
        for entry in logs:
            self.assertEqual(set(entry), {"id", "ts", "level", "message"})
        messages = " | ".join(entry["message"] for entry in logs)
        self.assertIn("Starting scrape", messages)
        self.assertIn("Detected Shopify", messages)
        self.assertIn("Scrape complete — 3 products", messages)
        self.assertTrue(any(entry["level"] == "success" for entry in logs))

        # The worker really used the Shopify JSON feed (limit + page params).
        self.assertIn(("/products.json", {"limit": ["1"]}), [(p, q) for _, p, q in site.store.requests if p == "/products.json"])
        self.assertTrue(any(p == "/products.json" and q.get("page") == ["1"] and q.get("limit") == ["250"] for _, p, q in site.store.requests))

        # ----- list + filters + sorting
        listing = self.products(job_id, per_page=2)
        self.assertEqual(listing["total"], 3)
        self.assertEqual(listing["pages"], 2)
        self.assertEqual(listing["page"], 1)
        self.assertEqual(listing["per_page"], 2)
        self.assertEqual(listing["job_status"], "completed")
        self.assertEqual(listing["categories"], [{"name": "Backpacks", "count": 1}, {"name": "Camp Kitchen", "count": 1}])
        self.assertEqual([item["id"] for item in listing["items"]], ["1001", "1002"])
        first = listing["items"][0]
        self.assertEqual(first["title"], "Trail Pack 30L")
        self.assertEqual(first["vendor"], "Pine & Peak")
        self.assertEqual(first["sku"], "TP-FOR-M")
        self.assertEqual(first["category"], "Backpacks")
        self.assertEqual(first["price"], 120.0)
        self.assertEqual(first["price_max"], 135.5)
        self.assertEqual(first["regular_price"], 150.0)
        self.assertEqual(first["currency"], "USD")
        self.assertIs(first["in_stock"], True)
        self.assertEqual(first["stock_status"], "in_stock")
        self.assertIs(first["on_sale"], True)
        self.assertEqual(first["variants_count"], 3)
        self.assertEqual(first["product_url"], base + "/products/trail-pack-30l")
        self.assertTrue(first["image"].startswith("https://cdn.shopify.com/"))

        page2 = self.products(job_id, per_page=2, page=2)
        self.assertEqual([item["id"] for item in page2["items"]], ["1003"])
        self.assertEqual(page2["items"][0]["title"], "Camp Stove")
        # Out-of-range pages clamp to the last page; huge per_page clamps to 100.
        self.assertEqual(self.products(job_id, per_page=2, page=99)["page"], 2)
        self.assertEqual(self.products(job_id, per_page=500)["per_page"], 100)

        self.assertEqual([i["id"] for i in self.products(job_id, q="stove")["items"]], ["1003"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="PEAK")["items"]], ["1001", "1002", "1003"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="backpacks")["items"]], ["1001"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="CS-1")["items"]], ["1003"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="nothing-matches")["items"]], [])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="out")["items"]], ["1002"])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="in")["items"]], ["1001", "1003"])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="unknown")["items"]], [])
        self.assertEqual([i["id"] for i in self.products(job_id, category="Camp Kitchen")["items"]], ["1003"])
        self.assertEqual([i["id"] for i in self.products(job_id, sort="price_asc")["items"]], ["1002", "1003", "1001"])
        self.assertEqual([i["id"] for i in self.products(job_id, sort="price_desc")["items"]], ["1001", "1003", "1002"])
        self.assertEqual([i["id"] for i in self.products(job_id, sort="title_asc")["items"]], ["1002", "1003", "1001"])
        self.assertEqual([i["id"] for i in self.products(job_id, sort="title_desc")["items"]], ["1001", "1003", "1002"])
        # Unknown filter/sort values fall back to defaults instead of erroring.
        fallback = self.products(job_id, stock="bogus", sort="bogus")
        self.assertEqual([i["id"] for i in fallback["items"]], ["1001", "1002", "1003"])

        # ----- product detail
        detail = self.product(job_id, "1001")
        self.assertEqual(detail["title"], "Trail Pack 30L")
        self.assertEqual(detail["platform"], "shopify")
        self.assertEqual(detail["source"], {"platform": "shopify", "method": "products_json"})
        self.assertEqual(detail["price"], 120.0)
        self.assertEqual(detail["price_max"], 135.5)
        self.assertEqual(detail["regular_price"], 150.0)
        self.assertEqual(detail["sale_price"], 120.0)
        self.assertTrue(detail["on_sale"])
        self.assertTrue(detail["in_stock"])
        self.assertEqual(detail["stock_status"], "in_stock")
        self.assertEqual(len(detail["variants"]), 3)
        self.assertEqual(len(detail["images"]), 2)
        self.assertEqual(detail["currency"], "USD")
        self.assertEqual(detail["brand"], "Pine & Peak")
        self.assertEqual(detail["vendor"], "Pine & Peak")
        self.assertEqual(detail["product_type"], "Backpacks")
        self.assertEqual(detail["categories"], ["Backpacks"])
        self.assertEqual(sorted(detail["tags"]), ["bags", "hiking"])
        self.assertEqual(detail["handle"], "trail-pack-30l")
        self.assertIn("Roomy 30L pack.", detail["description"])
        self.assertNotIn("<strong>", detail["description"])
        self.assertEqual(detail["featured_image"], detail["images"][0]["src"])
        self.assertEqual(detail["images"][0]["alt"], "Trail pack in forest")
        self.assertEqual(detail["gtin"], "0012345678905")
        self.assertEqual(detail["weight"], 900.0)
        self.assertEqual(detail["weight_unit"], "g")
        self.assertEqual(detail["attributes"], [])
        self.assertEqual(detail["options"][0], {"name": "Color", "values": ["Forest", "Sand"]})
        self.assertEqual(detail["options"][1], {"name": "Size", "values": ["M", "L"]})
        skus = [variant["sku"] for variant in detail["variants"]]
        self.assertEqual(skus, ["TP-FOR-M", "TP-FOR-L", "TP-SAND-L"])
        self.assertEqual(detail["variants"][0]["options"], {"Color": "Forest", "Size": "M"})
        self.assertEqual(detail["variants"][1]["stock_status"], "out_of_stock")
        self.assertFalse(detail["variants"][1]["in_stock"])
        self.assertEqual(detail["variants"][2]["price"], 135.5)
        self.assertFalse(detail["variants"][2]["on_sale"])
        self.assertEqual(detail["variants"][2]["image"], detail["images"][1]["src"])
        self.assertTrue(detail["product_url"].endswith("/products/trail-pack-30l"))
        self.assertTrue(detail["scraped_at"].endswith("Z"))
        self.assertEqual(detail["extra"], {})

        mug = self.product(job_id, "1002")
        self.assertEqual(mug["title"], "Café Mug — 12oz")
        self.assertFalse(mug["in_stock"])
        self.assertEqual(mug["stock_status"], "out_of_stock")
        self.assertEqual(mug["price"], 18.0)
        self.assertIsNone(mug["sale_price"])
        self.assertEqual(len(mug["variants"]), 1)
        self.assertEqual(mug["images"], [])
        self.assertIsNone(mug["featured_image"])
        self.assertEqual(mug["tags"], ["kitchen", "enamel"])

        self.assert_json_error(self.client.get(f"/api/jobs/{job_id}/products/no-such-id"), 404, "not_found")

        # ----- exports
        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp.mimetype, "text/csv")
        expected_csv_name = f"127.0.0.1_{job_id[:8]}_3-products.csv"
        self.assertEqual(csv_resp.headers["Content-Disposition"], f'attachment; filename="{expected_csv_name}"')
        # Export bodies are streamed: no Content-Length is set so responses can
        # exceed serverless buffered-response limits.
        self.assertNotIn("Content-Length", csv_resp.headers)
        self.assertEqual(csv_resp.headers["Cache-Control"], "no-store")
        self.assertTrue(csv_resp.data.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows), 6)  # header + 5 variants
        header = rows[0]
        col = {name: index for index, name in enumerate(header)}
        self.assertEqual([row[col["variant_sku"]] for row in rows[1:]], ["TP-FOR-M", "TP-FOR-L", "TP-SAND-L", "", "CS-1"])
        self.assertEqual([row[col["product_id"]] for row in rows[1:]], ["1001", "1001", "1001", "1002", "1003"])
        self.assertEqual(rows[1][col["title"]], "Trail Pack 30L")
        self.assertEqual(rows[1][col["variant_title"]], "Forest / M")
        self.assertEqual(float(rows[1][col["price"]]), 120.0)
        self.assertEqual(float(rows[1][col["regular_price"]]), 150.0)
        self.assertEqual(float(rows[1][col["sale_price"]]), 120.0)
        self.assertEqual(rows[1][col["on_sale"]], "true")
        self.assertEqual(rows[1][col["in_stock"]], "true")
        self.assertEqual(rows[1][col["currency"]], "USD")
        self.assertEqual(rows[1][col["option_1_value"]], "Forest")
        self.assertEqual(rows[1][col["option_2_value"]], "M")
        self.assertEqual(rows[4][col["stock_status"]], "out_of_stock")
        self.assertEqual(rows[4][col["variant_title"]], "Default Title")
        self.assertEqual(float(rows[5][col["price"]]), 89.0)
        self.assertEqual(rows[5][col["category" if "category" in col else "categories"]], "Camp Kitchen")

        json_resp = self.client.get(f"/api/jobs/{job_id}/export?format=json")
        self.assertEqual(json_resp.status_code, 200)
        self.assertEqual(json_resp.mimetype, "application/json")
        self.assertTrue(json_resp.headers["Content-Disposition"].endswith(f'{job_id[:8]}_3-products.json"'))
        payload = json_resp.get_json(force=True)
        self.assertEqual(payload["product_count"], 3)
        self.assertEqual(payload["job"]["id"], job_id)
        self.assertEqual(payload["job"]["settings"]["delay"], 0)
        self.assertEqual(payload["job"]["stats"]["variants"], 5)
        self.assertEqual([p["id"] for p in payload["products"]], ["1001", "1002", "1003"])
        self.assertEqual(payload["products"][0]["variants"][1]["sku"], "TP-FOR-L")
        self.assertEqual(payload["products"][1]["title"], "Café Mug — 12oz")

        xlsx_resp = self.client.get(f"/api/jobs/{job_id}/export?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertEqual(
            xlsx_resp.mimetype, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        self.assertTrue(xlsx_resp.data.startswith(b"PK"))
        workbook = load_workbook(io.BytesIO(xlsx_resp.data))
        self.assertEqual(workbook.sheetnames, ["Summary", "Products", "Variants", "Images", "Attributes"])
        self.assertEqual(workbook["Summary"]["B4"].value, "Pine & Peak")
        self.assertEqual(workbook["Summary"]["B6"].value, "Shopify")
        self.assertEqual(workbook["Summary"]["B10"].value, 3)  # Products
        self.assertEqual(workbook["Products"].max_row, 4)
        self.assertEqual(workbook["Variants"].max_row, 6)
        self.assertEqual(workbook["Images"].max_row, 3)
        self.assertEqual(workbook["Attributes"].max_row, 1)

        self.assert_json_error(self.client.get(f"/api/jobs/{job_id}/export?format=pdf"), 400, "bad_request")
        # Missing format defaults to CSV.
        default_csv = self.client.get(f"/api/jobs/{job_id}/export")
        self.assertEqual(default_csv.status_code, 200)
        self.assertEqual(default_csv.mimetype, "text/csv")

        # ----- overview / history
        overview = self.client.get("/api/overview").get_json()
        self.assertEqual(overview["total_jobs"], 1)
        self.assertEqual(overview["completed_jobs"], 1)
        self.assertEqual(overview["failed_jobs"], 0)
        self.assertEqual(overview["active_jobs"], 0)
        self.assertEqual(overview["total_products"], 3)

        history = self.client.get("/api/jobs").get_json()["jobs"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["id"], job_id)
        self.assertEqual(history[0]["status"], "completed")
        self.assertEqual(history[0]["stats"]["products"], 3)
        self.assertEqual(history[0]["platform"], "shopify")

        # ----- rerun, delete, conflicts
        rerun = self.client.post(f"/api/jobs/{job_id}/rerun")
        self.assertEqual(rerun.status_code, 202, rerun.get_data(as_text=True))
        rerun_payload = rerun.get_json()
        self.assertNotEqual(rerun_payload["id"], job_id)
        rerun_done = self.wait_job(rerun_payload["id"])
        self.assertEqual(rerun_done["status"], "completed")
        self.assertEqual(rerun_done["stats"]["products"], 3)
        self.assertEqual(rerun_done["settings"]["delay"], 0)

        self.assert_json_error(self.client.post(f"/api/jobs/{job_id}/cancel"), 409, "conflict")

        deleted = self.client.delete(f"/api/jobs/{job_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.get_json(), {"ok": True})
        self.assert_json_error(self.client.get(f"/api/jobs/{job_id}"), 404, "not_found")
        self.assert_json_error(self.client.get(f"/api/jobs/{job_id}/export?format=csv"), 404, "not_found")
        self.assert_json_error(self.client.get(f"/api/jobs/{job_id}/products/1001"), 404, "not_found")
        self.assert_json_error(self.client.delete(f"/api/jobs/{job_id}"), 404, "not_found")

        overview = self.client.get("/api/overview").get_json()
        self.assertEqual(overview["total_jobs"], 1)
        self.assertEqual(overview["total_products"], 3)
        self.assertEqual(self.client.get("/api/jobs").get_json()["jobs"][0]["id"], rerun_payload["id"])

        # log_limit parameter is honoured.
        limited = self.client.get(f"/api/jobs/{rerun_payload['id']}?log_limit=2").get_json()
        self.assertEqual(len(limited["logs"]), 2)
        self.assertEqual(limited["product_count"], 3)

    def test_max_products_limits_shopify_feed(self) -> None:
        site = ShopifySite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "max_products": 2, "delay": 0})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["stats"]["products"], 2)
        self.assertEqual(job["stats"]["variants"], 4)
        self.assertEqual([i["id"] for i in self.products(job["id"])["items"]], ["1001", "1002"])
        feed_calls = [(p, q) for _, p, q in site.store.requests if p == "/products.json"]
        self.assertTrue(any(q.get("limit") == ["2"] and q.get("page") == ["1"] for _, q in feed_calls), feed_calls)
        self.assertFalse(any(q.get("page") == ["2"] for _, q in feed_calls), feed_calls)

        # A limit larger than the catalog simply yields the whole catalog.
        job2 = self.run_job({"url": base, "max_products": 50, "delay": 0})
        self.assertEqual(job2["status"], "completed", job2.get("error"))
        self.assertEqual(job2["stats"]["products"], 3)

        # Forcing the "generic" platform is still honoured as an engine choice.
        generic = self.run_job({"url": base, "platform": "generic", "delay": 0})
        self.assertEqual(generic["platform"], "generic")
        self.assertEqual(generic["method"], "html")


# --------------------------------------------------------------------------- WooCommerce Store API
class WooApiJobTests(AppTestCase):
    def test_detect_woocommerce_store_api(self) -> None:
        site = WooSite()
        self.track(site.store)
        response = self.client.post("/api/detect", json={"url": site.store.base})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        data = response.get_json()
        self.assertEqual(data["platform"], "woocommerce")
        self.assertEqual(data["method"], "store_api")
        self.assertEqual(data["confidence"], "high")
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["store_name"], "Kiln & Co")
        self.assertEqual(data["estimated_products"], 3)
        self.assertTrue(data["signals"]["woocommerce"])

    def test_woocommerce_store_api_job_with_variation_enrichment(self) -> None:
        site = WooSite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0})
        job_id = job["id"]
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["platform"], "woocommerce")
        self.assertEqual(job["platform_label"], "WooCommerce")
        self.assertEqual(job["method"], "store_api")
        self.assertEqual(job["store_name"], "Kiln & Co")
        self.assertEqual(job["currency"], "USD")
        self.assertEqual(job["product_count"], 3)

        stats = job["stats"]
        self.assertEqual(stats["products"], 3)
        self.assertEqual(stats["variants"], 4)  # carafe has 2 real variations + 2 simple products
        self.assertEqual(stats["with_variants"], 1)
        self.assertEqual(stats["images"], 2)
        self.assertEqual(stats["in_stock"], 2)
        self.assertEqual(stats["out_of_stock"], 1)
        self.assertEqual(stats["on_sale"], 1)
        self.assertEqual(stats["avg_price"], 32.33)
        self.assertEqual(stats["min_price"], 20.0)
        self.assertEqual(stats["max_price"], 45.0)
        self.assertEqual(stats["currency"], "USD")
        self.assertEqual(stats["categories"], [{"name": "Tableware", "count": 2}])
        self.assertEqual(stats["method"], "store_api")

        # Store API pagination parameters and the variation page fetch both happened.
        api_calls = [(p, q) for _, p, q in site.store.requests if p == "/wp-json/wc/store/v1/products"]
        self.assertTrue(any(q.get("per_page") == ["100"] and q.get("page") == ["1"] and q.get("orderby") == ["id"] for _, q in api_calls))
        self.assertIn("/product/glazed-carafe/", site.store.requested_paths())

        listing = self.products(job_id)
        self.assertEqual([i["id"] for i in listing["items"]], ["501", "502", "503"])
        carafe_item, bowl_item, tray_item = listing["items"]

        self.assertEqual(carafe_item["title"], "Glazed Carafe")
        self.assertEqual(carafe_item["vendor"], "Kiln & Co")
        self.assertEqual(carafe_item["sku"], "CAR")
        self.assertEqual(carafe_item["category"], "Tableware")
        self.assertEqual(carafe_item["price"], 45.0)
        self.assertEqual(carafe_item["price_max"], 52.0)
        self.assertEqual(carafe_item["regular_price"], 45.0)
        self.assertIs(carafe_item["on_sale"], False)
        self.assertIs(carafe_item["in_stock"], True)
        self.assertEqual(carafe_item["stock_status"], "in_stock")
        self.assertEqual(carafe_item["variants_count"], 2)
        self.assertEqual(carafe_item["image"], base + "/img/carafe.jpg")
        self.assertEqual(carafe_item["product_url"], base + "/product/glazed-carafe/")
        self.assertEqual(carafe_item["currency"], "USD")

        self.assertEqual(bowl_item["title"], "Ash Serving Bowl")
        self.assertEqual(bowl_item["price"], 32.0)
        self.assertEqual(bowl_item["price_max"], 32.0)
        self.assertEqual(bowl_item["regular_price"], 38.0)
        self.assertIs(bowl_item["on_sale"], True)
        self.assertIs(bowl_item["in_stock"], True)
        self.assertEqual(bowl_item["variants_count"], 1)
        self.assertEqual(bowl_item["category"], "Tableware")
        self.assertEqual(bowl_item["image"], "")

        self.assertEqual(tray_item["title"], "Sold Out Tray")
        self.assertEqual(tray_item["price"], 20.0)
        self.assertIs(tray_item["in_stock"], False)
        self.assertEqual(tray_item["stock_status"], "out_of_stock")
        self.assertEqual(tray_item["category"], "")
        self.assertEqual(tray_item["variants_count"], 1)

        # ----- detail: enriched variable product
        carafe = self.product(job_id, "501")
        self.assertEqual(carafe["platform"], "woocommerce")
        self.assertEqual(carafe["source"], {"platform": "woocommerce", "method": "store_api"})
        self.assertEqual(carafe["title"], "Glazed Carafe")
        self.assertEqual(carafe["handle"], "glazed-carafe")
        self.assertEqual(carafe["product_url"], base + "/product/glazed-carafe/")
        self.assertEqual(carafe["price"], 45.0)
        self.assertEqual(carafe["price_max"], 52.0)
        self.assertEqual(carafe["regular_price"], 45.0)
        self.assertIsNone(carafe["sale_price"])
        self.assertFalse(carafe["on_sale"])
        self.assertTrue(carafe["in_stock"])
        self.assertEqual(carafe["stock_status"], "in_stock")
        self.assertEqual(carafe["currency"], "USD")
        self.assertEqual(carafe["sku"], "CAR")
        self.assertEqual(carafe["brand"], "Kiln & Co")
        self.assertEqual(carafe["vendor"], "Kiln & Co")
        self.assertEqual(carafe["categories"], ["Tableware"])
        self.assertEqual(carafe["tags"], ["Handmade"])
        self.assertEqual(carafe["rating"], 4.5)
        self.assertEqual(carafe["review_count"], 12)
        self.assertEqual(carafe["total_sales"], 87)
        self.assertEqual(carafe["weight"], 1.2)
        self.assertEqual(carafe["dimensions"], {"length": 10.0, "width": 10.0, "height": 24.0})
        self.assertEqual(carafe["description"], "Hand-thrown carafe with a glossy glaze.\nDishwasher safe.")
        self.assertEqual(carafe["short_description"], "Small-batch stoneware.")
        self.assertIn("<em>glossy</em>", carafe["description_html"])
        self.assertEqual(carafe["extra"]["type"], "variable")
        self.assertEqual(
            carafe["attributes"],
            [
                {"name": "Size", "values": ["Small", "Large"]},
                {"name": "Glaze", "values": ["Ash", "Ocean"]},
                {"name": "Care", "values": ["Dishwasher safe"]},
            ],
        )
        self.assertEqual(
            carafe["options"],
            [
                {"name": "Size", "values": ["Small", "Large"]},
                {"name": "Glaze", "values": ["Ash", "Ocean"]},
            ],
        )
        self.assertEqual([img["src"] for img in carafe["images"]], [base + "/img/carafe.jpg", base + "/img/carafe-2.jpg"])
        self.assertEqual(carafe["images"][0]["alt"], "Glazed Carafe")
        self.assertEqual(carafe["images"][1]["alt"], "Carafe close-up")
        self.assertEqual(carafe["featured_image"], base + "/img/carafe.jpg")

        self.assertEqual(len(carafe["variants"]), 2)
        large, small = carafe["variants"]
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
        self.assertEqual(large["image"], base + "/img/carafe-large.jpg")
        self.assertEqual(large["position"], 1)

        self.assertEqual(small["id"], "5012")
        self.assertEqual(small["title"], "Small / Ash")
        self.assertEqual(small["sku"], "CAR-S-ASH")
        self.assertEqual(small["options"], {"Size": "Small", "Glaze": "Ash"})
        self.assertEqual(small["price"], 45.0)
        self.assertEqual(small["regular_price"], 45.0)
        self.assertIsNone(small["sale_price"])
        self.assertFalse(small["on_sale"])
        self.assertFalse(small["in_stock"])
        self.assertEqual(small["stock_status"], "out_of_stock")
        self.assertEqual(small["image"], base + "/img/carafe.jpg")
        self.assertIsNone(small["dimensions"])
        self.assertEqual(small["position"], 2)

        # ----- detail: simple products
        bowl = self.product(job_id, "502")
        self.assertEqual(bowl["title"], "Ash Serving Bowl")
        self.assertEqual(bowl["price"], 32.0)
        self.assertEqual(bowl["regular_price"], 38.0)
        self.assertEqual(bowl["sale_price"], 32.0)
        self.assertTrue(bowl["on_sale"])
        self.assertTrue(bowl["in_stock"])
        self.assertEqual(bowl["stock_quantity"], 4)
        self.assertEqual(bowl["sku"], "BOWL-ASH")
        self.assertEqual(bowl["gtin"], "0012345678905")
        self.assertEqual(bowl["rating"], 4.8)
        self.assertEqual(bowl["review_count"], 5)
        self.assertEqual(bowl["categories"], ["Tableware"])
        self.assertEqual(bowl["description"], "Wheel-thrown serving bowl.")
        self.assertEqual(bowl["short_description"], "Food-safe glaze.")
        self.assertEqual(len(bowl["variants"]), 1)
        default_variant = bowl["variants"][0]
        self.assertEqual(default_variant["id"], "502-default")
        self.assertEqual(default_variant["title"], "Default")
        self.assertEqual(default_variant["sku"], "BOWL-ASH")
        self.assertEqual(default_variant["price"], 32.0)
        self.assertEqual(default_variant["regular_price"], 38.0)
        self.assertEqual(default_variant["sale_price"], 32.0)
        self.assertTrue(default_variant["on_sale"])
        self.assertTrue(default_variant["in_stock"])
        self.assertEqual(default_variant["stock_quantity"], 4)

        tray = self.product(job_id, "503")
        self.assertEqual(tray["title"], "Sold Out Tray")
        self.assertFalse(tray["in_stock"])
        self.assertEqual(tray["stock_status"], "out_of_stock")
        self.assertEqual(tray["price"], 20.0)
        self.assertFalse(tray["on_sale"])
        self.assertEqual(tray["options"], [])

        # ----- filtering / sorting over the enriched data
        self.assertEqual([i["id"] for i in self.products(job_id, sort="price_asc")["items"]], ["503", "502", "501"])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="out")["items"]], ["503"])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="in")["items"]], ["501", "502"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="carafe")["items"]], ["501"])
        self.assertEqual([i["id"] for i in self.products(job_id, category="Tableware")["items"]], ["501", "502"])

        # ----- CSV export carries the enriched variation prices
        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        col = {name: index for index, name in enumerate(rows[0])}
        self.assertEqual(len(rows), 5)  # header + 4 variants
        self.assertEqual([row[col["variant_sku"]] for row in rows[1:]], ["CAR-L-OCEAN", "CAR-S-ASH", "BOWL-ASH", "TRAY-OOS"])
        self.assertEqual(float(rows[1][col["price"]]), 52.0)
        self.assertEqual(float(rows[1][col["regular_price"]]), 58.0)
        self.assertEqual(rows[1][col["on_sale"]], "true")
        self.assertEqual(rows[1][col["stock_status"]], "in_stock")
        self.assertEqual(float(rows[2][col["price"]]), 45.0)
        self.assertEqual(rows[2][col["stock_status"]], "out_of_stock")
        self.assertEqual(rows[2][col["option_1_value"]], "Small")
        self.assertEqual(rows[2][col["option_2_value"]], "Ash")
        self.assertEqual(float(rows[3][col["price"]]), 32.0)
        self.assertEqual(rows[3][col["option_1_name"]], "")
        self.assertEqual(rows[4][col["stock_status"]], "out_of_stock")
        self.assertEqual(rows[1][col["currency"]], "USD")

    def test_store_api_pagination_error_keeps_partial_catalog(self) -> None:
        """A deep-page HTTP 400 (like the 25k-product Junaid Jamshed scrape) keeps earlier pages."""

        class PagingFailureWooSite(WooSite):
            def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
                if path == "/wp-json/wc/store/v1/products":
                    page = int((query.get("page") or ["1"])[0])
                    if page > 1:
                        # FakeStore JSON-encodes dict payloads and adds the content type.
                        return 400, {}, {"code": "rest_invalid_param", "message": "Invalid parameter(s): page"}
                return super()._handle(method, path, query, body)

        site = PagingFailureWooSite()
        self.track(site.store)
        with mock.patch("scraper.engines.woocommerce.PER_PAGE", 2):
            job = self.run_job({"url": site.store.base, "delay": 0})
        job_id = job["id"]

        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertIsNone(job["error"])
        self.assertEqual(job["product_count"], 2)
        self.assertEqual(job["stats"]["products"], 2)
        reason = job["stats"]["partial_reason"]
        self.assertIn("page 2", reason)
        self.assertIn("HTTP 400", reason)
        self.assertIn("Invalid parameter(s): page", reason)
        self.assertEqual(job["progress"]["message"], "Completed — partial catalog")
        self.assertTrue(
            any(entry["level"] == "warn" and "page 2" in entry["message"] for entry in job["logs"]),
            job["logs"],
        )

        listing = self.products(job_id)
        self.assertEqual(listing["total"], 2)
        self.assertEqual([item["id"] for item in listing["items"]], ["501", "502"])
        self.assertEqual(listing["job_status"], "completed")
        self.assertEqual(self.product(job_id, "501")["title"], "Glazed Carafe")

        # The partial catalog is fully exportable in all three formats.
        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertNotIn("Content-Length", csv_resp.headers)
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows), 4)  # header + 2 carafe variants + 1 bowl
        self.assertEqual([row[rows[0].index("product_id")] for row in rows[1:]], ["501", "501", "502"])

        json_resp = self.client.get(f"/api/jobs/{job_id}/export?format=json")
        self.assertEqual(json_resp.status_code, 200)
        payload = json_resp.get_json(force=True)
        self.assertEqual(payload["product_count"], 2)
        self.assertEqual(payload["job"]["stats"]["partial_reason"], reason)

        xlsx_resp = self.client.get(f"/api/jobs/{job_id}/export?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        workbook = load_workbook(io.BytesIO(xlsx_resp.data))
        self.assertEqual(workbook["Products"].max_row, 3)
        self.assertEqual(workbook["Variants"].max_row, 4)

    def test_store_api_without_variation_enrichment(self) -> None:
        site = WooSite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0, "fetch_variations": False})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["settings"]["fetch_variations"], False)
        self.assertEqual(job["stats"]["products"], 3)
        self.assertEqual(job["stats"]["variants"], 4)
        # The variable product page is never fetched when enrichment is disabled.
        self.assertNotIn("/product/glazed-carafe/", site.store.requested_paths())
        carafe = self.product(job["id"], "501")
        self.assertEqual(carafe["price"], 45.0)
        self.assertEqual(carafe["price_max"], 52.0)
        self.assertEqual(len(carafe["variants"]), 2)
        first = carafe["variants"][0]
        self.assertEqual(first["id"], "5011")
        self.assertEqual(first["title"], "Large / Ocean")
        self.assertEqual(first["options"], {"Size": "Large", "Glaze": "Ocean"})
        self.assertEqual(first["sku"], "CAR-L-OCEAN")
        self.assertIsNone(first["price"])
        self.assertIsNone(first["in_stock"])
        self.assertEqual(first["stock_status"], "unknown")
        self.assertEqual(first["image"], base + "/img/carafe.jpg")

    def test_include_out_of_stock_false(self) -> None:
        site = WooSite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0, "include_out_of_stock": False})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["stats"]["products"], 2)
        self.assertEqual(job["stats"]["out_of_stock"], 0)
        self.assertEqual(job["stats"]["in_stock"], 2)
        self.assertEqual(job["stats"]["variants"], 3)
        self.assertEqual([i["id"] for i in self.products(job["id"])["items"]], ["501", "502"])
        self.assert_json_error(self.client.get(f"/api/jobs/{job['id']}/products/503"), 404, "not_found")
        stats = job["stats"]
        # Average is computed over the two collected products only: (45 + 32) / 2.
        self.assertEqual(stats["avg_price"], 38.5)
        self.assertEqual(stats["min_price"], 32.0)
        self.assertEqual(stats["max_price"], 45.0)


# --------------------------------------------------------------------------- WooCommerce HTML fallback
class WooHtmlFallbackTests(AppTestCase):
    def test_detect_woocommerce_html_fallback_when_api_blocked_by_robots(self) -> None:
        site = WooSite(block_wp_json=True)
        self.track(site.store)
        base = site.store.base

        response = self.client.post("/api/detect", json={"url": base})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        data = response.get_json()
        self.assertEqual(data["platform"], "woocommerce")
        self.assertEqual(data["method"], "html")
        self.assertEqual(data["store_name"], "Kiln & Co")
        self.assertTrue(any("robots.txt disallows /wp-json/" in note for note in data["notes"]))
        # The Store API must not be requested at all when robots.txt disallows it.
        self.assertNotIn("/wp-json/wc/store/v1/products", site.store.requested_paths())

        # Turning robots checking off in detection lets the API probe through.
        response = self.client.post("/api/detect", json={"url": base, "respect_robots": False})
        data = response.get_json()
        self.assertEqual(data["platform"], "woocommerce")
        self.assertEqual(data["method"], "store_api")
        self.assertEqual(data["estimated_products"], 3)

    def test_woocommerce_html_sitemap_crawl(self) -> None:
        site = WooSite(block_wp_json=True)
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0})
        job_id = job["id"]
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["platform"], "woocommerce")
        self.assertEqual(job["method"], "html")
        self.assertEqual(job["store_name"], "Kiln & Co")
        self.assertEqual(job["currency"], "USD")
        self.assertEqual(job["product_count"], 3)
        self.assertTrue(any("robots.txt disallows /wp-json/" in entry["message"] for entry in job["logs"] if entry["level"] in ("info", "warn")))
        self.assertTrue(any("via sitemap" in entry["message"] for entry in job["logs"] if entry["level"] == "info"))

        stats = job["stats"]
        self.assertEqual(stats["products"], 3)
        self.assertEqual(stats["variants"], 4)
        self.assertEqual(stats["with_variants"], 1)
        self.assertEqual(stats["images"], 2)
        self.assertEqual(stats["in_stock"], 2)
        self.assertEqual(stats["out_of_stock"], 1)
        self.assertEqual(stats["on_sale"], 1)
        self.assertEqual(stats["avg_price"], 32.33)
        self.assertEqual(stats["min_price"], 20.0)
        self.assertEqual(stats["max_price"], 45.0)
        self.assertEqual(stats["currency"], "USD")
        self.assertEqual(stats["categories"], [{"name": "Tableware", "count": 2}])
        self.assertEqual(stats["method"], "html")

        requested = site.store.requested_paths()
        # Discovery went through the product sitemap only, and never fetched listings.
        self.assertIn("/wp-sitemap.xml", requested)
        self.assertIn("/wp-sitemap-posts-product-1.xml", requested)
        self.assertNotIn("/wp-sitemap-posts-page-1.xml", requested)
        self.assertNotIn("/wp-sitemap-posts-post-1.xml", requested)
        self.assertNotIn("/wp-sitemap-taxonomies-product_cat-1.xml", requested)
        self.assertNotIn("/shop/", requested)
        # No Store API call was made anywhere in the job.
        self.assertFalse(any(path.startswith("/wp-json/") for path in requested), requested)
        for product_path in ("/product/glazed-carafe/", "/product/ash-serving-bowl/", "/product/sold-out-tray/"):
            self.assertIn(product_path, requested)

        listing = self.products(job_id)
        self.assertEqual([i["id"] for i in listing["items"]], ["501", "502", "503"])

        carafe = self.product(job_id, "501")
        self.assertEqual(carafe["title"], "Glazed Carafe")
        self.assertEqual(carafe["platform"], "woocommerce")
        self.assertEqual(carafe["source"], {"platform": "woocommerce", "method": "html"})
        self.assertEqual(carafe["id"], "501")  # from the postid-501 body class
        self.assertEqual(carafe["handle"], "glazed-carafe")
        self.assertEqual(carafe["product_url"], base + "/product/glazed-carafe/")
        self.assertEqual(carafe["price"], 45.0)
        self.assertEqual(carafe["price_max"], 52.0)
        self.assertEqual(carafe["regular_price"], 45.0)
        self.assertFalse(carafe["on_sale"])
        self.assertTrue(carafe["in_stock"])
        self.assertEqual(carafe["stock_status"], "in_stock")
        self.assertEqual(carafe["currency"], "USD")
        self.assertEqual(carafe["sku"], "CAR")
        self.assertEqual(carafe["brand"], "Kiln & Co")
        self.assertEqual(carafe["vendor"], "Kiln & Co")
        self.assertEqual(carafe["categories"], ["Tableware"])
        self.assertEqual(carafe["tags"], ["Handmade"])
        self.assertEqual(carafe["product_type"], "Tableware")
        self.assertEqual([img["src"] for img in carafe["images"]], [base + "/img/carafe.jpg", base + "/img/carafe-2.jpg"])
        self.assertEqual(carafe["featured_image"], base + "/img/carafe.jpg")
        self.assertEqual(carafe["description"], "Hand-thrown carafe with a glossy glaze.\nDishwasher safe")
        self.assertEqual(carafe["short_description"], "Small-batch stoneware.")
        self.assertEqual(
            carafe["attributes"],
            [{"name": "Size", "values": ["Large", "Small"]}, {"name": "Glaze", "values": ["Ash", "Ocean"]}],
        )
        self.assertEqual(len(carafe["variants"]), 2)
        large, small = carafe["variants"]
        self.assertEqual(large["id"], "5011")
        self.assertEqual(large["title"], "Large / Ocean")
        self.assertEqual(large["options"], {"Size": "Large", "Glaze": "Ocean"})
        self.assertEqual(large["price"], 52.0)
        self.assertEqual(large["regular_price"], 58.0)
        self.assertEqual(large["sale_price"], 52.0)
        self.assertTrue(large["on_sale"])
        self.assertTrue(large["in_stock"])
        self.assertEqual(large["image"], base + "/img/carafe-large.jpg")
        self.assertEqual(small["id"], "5012")
        self.assertEqual(small["title"], "Small / Ash")
        self.assertEqual(small["price"], 45.0)
        self.assertEqual(small["regular_price"], 45.0)
        self.assertIsNone(small["sale_price"])
        self.assertFalse(small["on_sale"])
        self.assertFalse(small["in_stock"])
        self.assertEqual(small["stock_status"], "out_of_stock")
        self.assertEqual(small["image"], base + "/img/carafe.jpg")

        bowl = self.product(job_id, "502")
        self.assertEqual(bowl["title"], "Ash Serving Bowl")
        self.assertEqual(bowl["id"], "502")
        self.assertEqual(bowl["price"], 32.0)
        self.assertEqual(bowl["price_max"], 32.0)
        self.assertEqual(bowl["regular_price"], 38.0)
        self.assertEqual(bowl["sale_price"], 32.0)
        self.assertTrue(bowl["on_sale"])
        self.assertTrue(bowl["in_stock"])
        self.assertEqual(bowl["currency"], "USD")
        self.assertEqual(bowl["sku"], "BOWL-ASH")
        self.assertEqual(bowl["categories"], ["Tableware"])
        self.assertEqual(bowl["description"], "Wheel-thrown serving bowl.")
        self.assertEqual(bowl["short_description"], "Food-safe glaze.")
        self.assertEqual(len(bowl["variants"]), 1)
        self.assertEqual(bowl["variants"][0]["id"], "502-default")
        self.assertEqual(bowl["variants"][0]["price"], 32.0)
        self.assertEqual(bowl["variants"][0]["regular_price"], 38.0)
        self.assertTrue(bowl["variants"][0]["on_sale"])
        self.assertTrue(bowl["variants"][0]["in_stock"])
        self.assertEqual(bowl["images"], [])
        self.assertEqual(bowl["attributes"], [])
        self.assertEqual(bowl["options"], [])
        self.assertEqual(bowl["brand"], "Kiln & Co")  # from JSON-LD

        tray = self.product(job_id, "503")
        self.assertEqual(tray["title"], "Sold Out Tray")
        self.assertEqual(tray["price"], 20.0)
        self.assertEqual(tray["regular_price"], 20.0)
        self.assertIsNone(tray["sale_price"])
        self.assertFalse(tray["on_sale"])
        self.assertFalse(tray["in_stock"])
        self.assertEqual(tray["stock_status"], "out_of_stock")
        self.assertEqual(tray["currency"], "USD")
        self.assertEqual(tray["sku"], "TRAY-OOS")
        self.assertEqual(tray["categories"], [])
        self.assertEqual(len(tray["variants"]), 1)
        self.assertFalse(tray["variants"][0]["in_stock"])
        self.assertEqual(tray["variants"][0]["stock_status"], "out_of_stock")

        # Sorting / filtering works the same for HTML-collected products.
        self.assertEqual([i["id"] for i in self.products(job_id, sort="price_asc")["items"]], ["503", "502", "501"])
        self.assertEqual([i["id"] for i in self.products(job_id, stock="out")["items"]], ["503"])
        self.assertEqual([i["id"] for i in self.products(job_id, q="bowl")["items"]], ["502"])

    def test_woocommerce_html_crawl_respects_filters_and_limits(self) -> None:
        site = WooSite(block_wp_json=True)
        self.track(site.store)
        base = site.store.base

        # Out-of-stock products are dropped by emit, leaving 2 of the 3 crawled pages.
        job = self.run_job({"url": base, "delay": 0, "include_out_of_stock": False})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["method"], "html")
        self.assertEqual(job["stats"]["products"], 2)
        self.assertEqual(job["stats"]["variants"], 3)
        self.assertEqual(job["stats"]["in_stock"], 2)
        self.assertEqual(job["stats"]["out_of_stock"], 0)
        self.assertEqual([i["id"] for i in self.products(job["id"])["items"]], ["501", "502"])

        # max_products stops the crawl early (after carafe + bowl).
        job2 = self.run_job({"url": base, "delay": 0, "max_products": 2})
        self.assertEqual(job2["status"], "completed", job2.get("error"))
        self.assertEqual(job2["stats"]["products"], 2)
        self.assertEqual([i["id"] for i in self.products(job2["id"])["items"]], ["501", "502"])
        self.assertEqual(job2["progress"]["found"], 2)

    def test_respect_robots_off_uses_store_api_directly(self) -> None:
        site = WooSite(block_wp_json=True)
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0, "respect_robots": False})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["platform"], "woocommerce")
        self.assertEqual(job["method"], "store_api")
        self.assertEqual(job["settings"]["respect_robots"], False)
        self.assertEqual(job["stats"]["products"], 3)
        self.assertIn("/wp-json/wc/store/v1/products", site.store.requested_paths())
        self.assertNotIn("/wp-sitemap-posts-product-1.xml", site.store.requested_paths())


# --------------------------------------------------------------------------- generic HTML engine
class GenericHtmlJobTests(AppTestCase):
    def test_generic_jsonld_sitemap_crawl(self) -> None:
        site = GenericSite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0})
        job_id = job["id"]
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["platform"], "generic")
        self.assertEqual(job["method"], "html")
        self.assertEqual(job["store_name"], "Willow Home")
        self.assertEqual(job["currency"], "EUR")
        self.assertTrue(any("generic" in entry["message"].lower() for entry in job["logs"] if entry["level"] == "info"))

        stats = job["stats"]
        self.assertEqual(stats["products"], 2)
        self.assertEqual(stats["variants"], 2)
        self.assertEqual(stats["images"], 1)
        self.assertEqual(stats["in_stock"], 1)
        self.assertEqual(stats["out_of_stock"], 1)
        self.assertEqual(stats["on_sale"], 0)
        self.assertEqual(stats["avg_price"], 49.5)
        self.assertEqual(stats["min_price"], 10.0)
        self.assertEqual(stats["max_price"], 89.0)
        self.assertEqual(stats["currency"], "EUR")
        # Every category on a product counts towards the category breakdown; the
        # stored primary "category" (used for filtering) is the first one.
        self.assertEqual(stats["categories"], [{"name": "Lamps", "count": 1}, {"name": "Lighting", "count": 1}])

        requested = site.store.requested_paths()
        self.assertIn("/sitemap.xml", requested)
        self.assertIn("/products/willow-lamp", requested)
        self.assertIn("/products/linen-cushion", requested)
        self.assertNotIn("/about", requested)
        self.assertNotIn("/cart/", requested)
        self.assertNotIn("/products/", requested)

        listing = self.products(job_id)
        self.assertEqual([i["title"] for i in listing["items"]], ["Willow Lamp", "Linen Cushion"])
        lamp_item, cushion_item = listing["items"]
        self.assertTrue(lamp_item["id"].startswith("willow-lamp-"))
        self.assertEqual(lamp_item["price"], 89.0)
        self.assertEqual(lamp_item["price_max"], 89.0)
        self.assertEqual(lamp_item["regular_price"], 89.0)
        self.assertEqual(lamp_item["currency"], "EUR")
        self.assertEqual(lamp_item["sku"], "WL-01")
        self.assertEqual(lamp_item["category"], "Lighting")
        self.assertEqual(lamp_item["image"], base + "/img/lamp.jpg")
        self.assertEqual(lamp_item["product_url"], base + "/products/willow-lamp")
        self.assertIs(lamp_item["in_stock"], True)
        self.assertEqual(lamp_item["variants_count"], 1)

        self.assertTrue(cushion_item["id"].startswith("linen-cushion-"))
        self.assertEqual(cushion_item["price"], 10.0)
        self.assertEqual(cushion_item["price_max"], 25.5)
        self.assertEqual(cushion_item["regular_price"], 10.0)
        self.assertIs(cushion_item["in_stock"], False)
        self.assertEqual(cushion_item["stock_status"], "out_of_stock")
        self.assertEqual(cushion_item["image"], "")
        self.assertEqual(cushion_item["category"], "")

        lamp = self.product(job_id, lamp_item["id"])
        self.assertEqual(lamp["platform"], "generic")
        self.assertEqual(lamp["source"], {"platform": "generic", "method": "html"})
        self.assertEqual(lamp["title"], "Willow Lamp")
        self.assertEqual(lamp["handle"], "willow-lamp")
        self.assertEqual(lamp["brand"], "Willow Home")
        self.assertEqual(lamp["vendor"], "Willow Home")
        self.assertEqual(lamp["categories"], ["Lighting", "Lamps"])
        self.assertEqual(lamp["product_type"], "Lighting")
        self.assertEqual(lamp["description"], "Warm oak lamp with a linen shade.")
        self.assertEqual(lamp["images"][0]["src"], base + "/img/lamp.jpg")
        self.assertEqual(lamp["featured_image"], base + "/img/lamp.jpg")
        self.assertEqual(lamp["variants"][0]["id"], lamp["id"] + "-default")
        self.assertEqual(lamp["variants"][0]["price"], 89.0)
        self.assertTrue(lamp["variants"][0]["in_stock"])
        self.assertEqual(lamp["extra"].get("offers_count"), 1)

        cushion = self.product(job_id, cushion_item["id"])
        self.assertEqual(cushion["title"], "Linen Cushion")
        self.assertEqual(cushion["handle"], "linen-cushion")
        self.assertEqual(cushion["sku"], "LC-02")
        self.assertEqual(cushion["brand"], "")
        self.assertEqual(cushion["categories"], [])
        self.assertFalse(cushion["in_stock"])
        self.assertEqual(cushion["variants"][0]["stock_status"], "out_of_stock")
        self.assertEqual(cushion["images"], [])

        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows), 3)
        col = {name: index for index, name in enumerate(rows[0])}
        self.assertEqual([row[col["title"]] for row in rows[1:]], ["Willow Lamp", "Linen Cushion"])
        self.assertEqual(rows[1][col["platform"]], "generic")
        self.assertEqual(rows[1][col["currency"]], "EUR")

        # Forcing platform=shopify on this store falls back to an HTML crawl using /products/ URLs.
        forced = self.run_job({"url": base, "platform": "shopify", "delay": 0})
        self.assertEqual(forced["platform"], "shopify")
        self.assertEqual(forced["method"], "html")
        self.assertEqual(forced["stats"]["products"], 2)

    def test_detect_generic(self) -> None:
        site = GenericSite()
        self.track(site.store)
        response = self.client.post("/api/detect", json={"url": site.store.base})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        data = response.get_json()
        self.assertEqual(data["platform"], "generic")
        self.assertEqual(data["method"], "html")
        self.assertEqual(data["store_name"], "Willow Home")
        self.assertEqual(data["confidence"], "low")
        self.assertFalse(data["signals"]["shopify"])
        self.assertFalse(data["signals"]["woocommerce"])
        self.assertTrue(data["signals"]["landing_page_loaded"])


# --------------------------------------------------------------------------- robots.txt enforcement
class RobotsEnforcementTests(AppTestCase):
    def test_robots_disallow_everything(self) -> None:
        site = RobotsSite()
        self.track(site.store)
        base = site.store.base

        detect_resp = self.client.post("/api/detect", json={"url": base})
        data = self.assert_json_error(detect_resp, 422, "robots_disallowed")
        self.assertIn("robots.txt", data["error"].lower())
        self.assertEqual(site.store.requested_paths(), ["/robots.txt"])

        job = self.run_job({"url": base, "delay": 0})
        self.assertEqual(job["status"], "failed")
        self.assertIn("robots.txt", job["error"].lower())
        self.assertEqual(job["stats"]["products"], 0)
        self.assertEqual(job["product_count"], 0)
        self.assertEqual(job["progress"]["phase"], "failed")
        self.assertTrue(any(entry["level"] == "error" for entry in job["logs"]))
        self.assertNotIn("/", site.store.requested_paths())
        self.assertNotIn("/product/ember-candle", site.store.requested_paths())
        # A failed job with no products has nothing to export.
        self.assert_json_error(self.client.get(f"/api/jobs/{job['id']}/export?format=csv"), 404, "empty")
        self.assertEqual(self.products(job["id"])["items"], [])
        self.assertEqual(self.products(job["id"])["total"], 0)

        overview = self.client.get("/api/overview").get_json()
        self.assertEqual(overview["failed_jobs"], 1)

        # Failed jobs can be deleted without being cancelled first.
        self.assertEqual(self.client.delete(f"/api/jobs/{job['id']}").status_code, 200)

    def test_respect_robots_false_allows_crawl(self) -> None:
        site = RobotsSite()
        self.track(site.store)
        base = site.store.base

        job = self.run_job({"url": base, "delay": 0, "respect_robots": False})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["settings"]["respect_robots"], False)
        self.assertEqual(job["platform"], "generic")
        self.assertEqual(job["method"], "html")
        self.assertEqual(job["stats"]["products"], 1)
        listing = self.products(job["id"])
        self.assertEqual([i["title"] for i in listing["items"]], ["Ember Candle"])
        ember = self.product(job["id"], listing["items"][0]["id"])
        self.assertEqual(ember["price"], 24.0)
        self.assertEqual(ember["currency"], "USD")
        self.assertEqual(ember["sku"], "CAN-3")
        self.assertEqual(ember["brand"], "Ember")
        self.assertTrue(ember["in_stock"])
        self.assertEqual(ember["description"], "Cedar and smoke, hand-poured.")
        self.assertEqual(ember["product_url"], base + "/product/ember-candle")
        # Without robots restrictions the sitemaps are probed (and 404 here), so
        # discovery falls back to scanning links on the homepage.
        self.assertTrue(any("via links" in entry["message"] for entry in job["logs"] if entry["level"] == "info"))


# --------------------------------------------------------------------------- empty catalog / cancel
class EdgeCaseTests(AppTestCase):
    def test_empty_catalog_fails_with_clear_error(self) -> None:
        def route(method: str, path: str, query: dict[str, list[str]], body: bytes):
            if path == "/robots.txt":
                return 200, TEXT_HEADERS, "User-agent: *\nAllow: /\n"
            if path == "/":
                return 200, HTML_HEADERS, html_page("Empty Store", "<h1>Empty Store</h1><p>Nothing here yet.</p>")
            return 404, HTML_HEADERS, "<html><body>Not found</body></html>"

        store = self.track(FakeStore(route))
        job = self.run_job({"url": store.base, "delay": 0})
        self.assertEqual(job["status"], "failed")
        self.assertIn("No product pages could be discovered", job["error"])
        self.assertEqual(job["product_count"], 0)
        self.assertEqual(job["progress"]["phase"], "failed")

    def test_failed_job_keeps_collected_products_browsable_and_exportable(self) -> None:
        """When a cookie-cutter failure ends the job, earlier products must remain available."""

        class PagingFailureShopifySite(ShopifySite):
            def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
                if path == "/products.json":
                    page = int((query.get("page") or ["1"])[0])
                    if page > 1:
                        return 400, {}, {"errors": "invalid page"}
                return super()._handle(method, path, query, body)

        site = PagingFailureShopifySite()
        self.track(site.store)
        with mock.patch("scraper.engines.shopify.PAGE_SIZE", 2):
            job = self.run_job({"url": site.store.base, "delay": 0})
        job_id = job["id"]

        self.assertEqual(job["status"], "failed")
        self.assertIn("HTTP 400", job["error"])
        self.assertEqual(job["product_count"], 2)
        self.assertEqual(job["stats"]["products"], 2)
        self.assertEqual(job["progress"]["phase"], "failed")
        self.assertEqual(job["progress"]["found"], 2)

        listing = self.products(job_id)
        self.assertEqual(listing["total"], 2)
        self.assertEqual(listing["job_status"], "failed")
        self.assertEqual([item["id"] for item in listing["items"]], ["1001", "1002"])
        self.assertEqual(self.product(job_id, "1001")["title"], "Trail Pack 30L")

        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows), 5)  # header + 3 trail-pack variants + 1 mug

        json_resp = self.client.get(f"/api/jobs/{job_id}/export?format=json")
        self.assertEqual(json_resp.status_code, 200)
        payload = json_resp.get_json(force=True)
        self.assertEqual(payload["product_count"], 2)
        self.assertEqual([p["id"] for p in payload["products"]], ["1001", "1002"])

        xlsx_resp = self.client.get(f"/api/jobs/{job_id}/export?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        workbook = load_workbook(io.BytesIO(xlsx_resp.data))
        self.assertEqual(workbook["Products"].max_row, 3)
        self.assertEqual(workbook["Variants"].max_row, 5)

    def test_cancel_running_job_preserves_partial_results(self) -> None:
        site = WooSite(block_wp_json=True)
        self.track(site.store)
        base = site.store.base

        created = self.post_job({"url": base, "delay": 0.3, "respect_robots": True})
        job_id = created["id"]

        def first_product_collected() -> bool:
            state = self.client.get(f"/api/jobs/{job_id}").get_json()
            return state["product_count"] >= 1

        self.assertTrue(wait_for(first_product_collected, timeout=25.0, interval=0.03), "crawler never produced a first product")
        cancel_resp = self.client.post(f"/api/jobs/{job_id}/cancel")
        self.assertEqual(cancel_resp.status_code, 200, cancel_resp.get_data(as_text=True))
        self.assertTrue(cancel_resp.get_json()["cancel_requested"])

        job = self.wait_job(job_id)
        self.assertEqual(job["status"], "cancelled", job)
        self.assertIsNone(job["error"])
        self.assertEqual(job["progress"]["phase"], "cancelled")
        products_collected = job["product_count"]
        self.assertGreaterEqual(products_collected, 1)
        self.assertLess(products_collected, 3)  # stopped before the whole catalog was crawled
        self.assertEqual(job["stats"]["products"], products_collected)
        self.assertTrue(any(entry["level"] == "warn" and "cancelled" in entry["message"].lower() for entry in job["logs"]))

        # Partial results remain browsable and exportable.
        listing = self.products(job_id)
        self.assertEqual(listing["total"], products_collected)
        self.assertEqual(listing["job_status"], "cancelled")
        csv_resp = self.client.get(f"/api/jobs/{job_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"), newline="")))
        self.assertEqual(len(rows) - 1, listing["total"] + sum(1 for item in listing["items"] if item["variants_count"] > 1))

        # Cancelling again is a conflict; the cancelled job can be removed.
        self.assert_json_error(self.client.post(f"/api/jobs/{job_id}/cancel"), 409, "conflict")
        self.assertEqual(self.client.delete(f"/api/jobs/{job_id}").status_code, 200)
        self.assertEqual(self.client.get("/api/overview").get_json()["total_jobs"], 0)


if __name__ == "__main__":
    unittest.main()
