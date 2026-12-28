"""HTML fallback crawler: discovers product URLs via sitemaps or navigation and parses pages."""

from __future__ import annotations

import re
from collections import deque
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from lxml import etree

from ..common import (
    JobCancelled,
    RobotsDisallowed,
    ScrapeError,
    clean_text,
    dedupe_strings,
    domain_from_url,
    store_origin,
)
from .context import JobContext
from .html_extract import parse_html_product

MAX_SITEMAPS = 60
MAX_URLS = 10000
COMMON_SITEMAP_PATHS = (
    "/sitemap_index.xml",
    "/wp-sitemap.xml",
    "/sitemap.xml",
    "/product-sitemap.xml",
    "/wp-sitemap-posts-product-1.xml",
)
NON_PRODUCT_BITS = (
    "/cart",
    "/checkout",
    "/my-account",
    "/account",
    "/wishlist",
    "/compare",
    "/login",
    "/register",
    "/wp-json/",
    "/wp-content/",
    "/wp-admin/",
    "/wp-login",
    "/feed/",
    "/product-category/",
    "/product-tag/",
    "/collections/",
    "/blogs/",
    "/pages/",
    "/cdn/",
    "/products.json",
)
LISTING_PATHS = (
    "/shop",
    "/store",
    "/catalog",
    "/products",
    "/product",
    "/collections",
    "/collections/all",
    "/all",
)
EXCLUDED_EXTENSIONS = (
    ".xml", ".json", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf", ".zip", ".css", ".js", ".ico", ".avif",
)


def _localname(element: Any) -> str:
    try:
        tag = element.tag
    except Exception:
        return ""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(xml_text: str) -> dict[str, Any]:
    """Parse a sitemap index or urlset into {'type': ..., 'locs': [...]}"""
    if not xml_text:
        return {"type": "", "locs": []}
    try:
        parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
        root = etree.fromstring(xml_text.encode("utf-8", errors="ignore"), parser=parser)
    except Exception:
        return {"type": "", "locs": []}
    if root is None:
        return {"type": "", "locs": []}
    root_name = _localname(root)
    kind = ""
    if root_name == "sitemapindex":
        kind = "index"
    elif root_name == "urlset":
        kind = "urlset"
    elif root_name == "sitemap":
        kind = "index"
    else:
        return {"type": "", "locs": []}

    locs: list[str] = []
    for element in root.iter():
        name = _localname(element)
        if kind == "index" and name != "sitemap":
            continue
        if kind == "urlset" and name != "url":
            continue
        for child in element:
            if _localname(child) == "loc" and child.text:
                loc = clean_text(child.text)
                if loc.startswith(("http://", "https://")):
                    locs.append(loc)
    return {"type": kind, "locs": dedupe_strings(locs)}


def _is_product_sitemap(url: str) -> bool:
    lower = url.lower()
    if "product_updates" in lower or "product-updates" in lower or "product_update" in lower:
        return False
    if "wp-sitemap-posts-product" in lower:
        return True
    if "sitemap_products" in lower or "sitemap-products" in lower or "sitemap_product" in lower:
        return True
    filename = (urlsplit(lower).path.rsplit("/", 1)[-1] or "")
    return bool(re.search(r"product[-_]?sitemap", filename))


def _is_secondary_product_sitemap(url: str) -> bool:
    lower = url.lower()
    return any(word in lower for word in ("shop-sitemap", "store-sitemap", "catalog-sitemap", "products-sitemap"))


def _dedupe_urls(urls: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for url in urls:
        url = urldefrag(url)[0]
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def _is_product_url(url: str, mode: str, from_product_sitemap: bool) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    path = (parts.path or "/").lower()
    full = path + ("?" + parts.query.lower() if parts.query else "")
    # Shopify also serves collection-scoped product URLs
    # (/collections/<collection>/products/<handle>); keep those while still
    # rejecting plain /collections/ listings.
    collection_scoped = mode == "shopify" and bool(re.search(r"/collections/[^/]+/products/[^/]+", path))
    if any(bit in full for bit in NON_PRODUCT_BITS) and not collection_scoped:
        return False
    filename = path.rsplit("/", 1)[-1]
    if filename.endswith(EXCLUDED_EXTENSIONS) or not path or path == "/":
        return False
    if from_product_sitemap:
        # Product sitemaps occasionally list the shop/catalog landing page too
        # (e.g. WooCommerce's /shop/). Those are listings, not products.
        normalized = path.rstrip("/") or "/"
        if normalized in LISTING_PATHS:
            return False
        if re.search(r"/(shop|store|catalog|collections)/(page/\d+|category|tag|brand|brands)(/|$)", path):
            return False
        return True
    if mode == "woocommerce":
        return "/product/" in path and path.rstrip("/") != "/product"
    if mode == "shopify":
        return "/products/" in path and path.rstrip("/") != "/products"
    return bool(re.search(r"/(product|products|item|items|dp|goods|p)/[^/]+", path))


def _sitemap_priority(url: str, mode: str) -> int:
    if _is_product_sitemap(url):
        return 0
    if _is_secondary_product_sitemap(url):
        return 1
    if any(word in url.lower() for word in ("shop", "store", "catalog")):
        return 2
    return 5


def _discover_from_sitemaps(ctx: JobContext, mode: str, limit_needed: int) -> list[str]:
    base = ctx.store_url
    queue: list[str] = []
    seen_seed: set[str] = set()

    def add_seed(url: str) -> None:
        if url and url not in seen_seed:
            seen_seed.add(url)
            queue.append(url)

    try:
        for sitemap_url in ctx.fetcher.sitemaps(base):
            add_seed(sitemap_url)
    except JobCancelled:
        raise
    except Exception:
        pass
    for path in COMMON_SITEMAP_PATHS:
        add_seed(base + path)

    visited: set[str] = set()
    checked = 0
    urls: list[str] = []

    while queue and len(urls) < limit_needed and checked < MAX_SITEMAPS:
        ctx.check_cancel()
        sitemap_url = queue.pop(0)
        if sitemap_url in visited:
            continue
        visited.add(sitemap_url)
        if not ctx.fetcher.allowed(sitemap_url):
            ctx.log("debug", f"robots.txt disallows sitemap {sitemap_url}; skipping.")
            continue
        try:
            response = ctx.fetcher.get(sitemap_url)
        except JobCancelled:
            raise
        except ScrapeError as exc:
            ctx.log("debug", f"Sitemap not available ({sitemap_url}): {exc}")
            continue
        checked += 1
        parsed = parse_sitemap(response.text)
        ctx.progress(
            processed=0,
            total=None,
            phase="discover",
            unit="pages",
            message=f"Reading sitemaps… {checked} checked · {len(urls)} product URLs found",
        )
        if parsed["type"] == "index":
            locs = parsed["locs"]
            product_children = [u for u in locs if _is_product_sitemap(u)]
            secondary_children = [u for u in locs if u not in product_children and _is_secondary_product_sitemap(u)]
            if product_children:
                chosen = product_children + secondary_children
            elif secondary_children:
                chosen = secondary_children
            else:
                # Sitemap indexes with non-obvious child names: only follow names
                # that plausibly hold products, never blog/post/page sitemaps.
                chosen = [
                    u
                    for u in locs
                    if any(word in u.lower() for word in ("product", "shop", "store", "catalog"))
                    and not any(word in u.lower() for word in ("post", "page", "category", "tag", "author", "news", "blog", "docs", "documentation"))
                ]
            chosen = sorted(dedupe_strings(chosen), key=lambda u: _sitemap_priority(u, mode))
            for child in reversed(chosen):
                if child not in visited:
                    queue.insert(0, child)
        elif parsed["type"] == "urlset":
            from_product_map = _is_product_sitemap(sitemap_url)
            for loc in parsed["locs"]:
                if _is_product_url(loc, mode, from_product_map):
                    urls.append(loc)
                    if len(urls) >= limit_needed:
                        break

    return _dedupe_urls(urls)[:limit_needed]


def _same_site(url: str, base: str) -> bool:
    host_a = domain_from_url(url)
    host_b = domain_from_url(base)
    return host_a == host_b


def _is_listing_candidate(url: str, base: str, mode: str) -> bool:
    if not _same_site(url, base):
        return False
    try:
        path = (urlsplit(url).path or "/").lower()
    except ValueError:
        return False
    if any(bit in path for bit in ("/cart", "/checkout", "/account", "/login", "/wishlist", "/wp-", "/cdn/")):
        return False
    if _is_product_url(url, mode, False):
        return False
    if mode == "shopify":
        return bool(re.search(r"/collections(/[^/]+)?/?$", path)) and "/products/" not in path
    if mode == "woocommerce":
        return bool(re.search(r"/(shop|store|product-category|product-tag)(/|$)", path))
    return bool(re.search(r"/(shop|store|collections?|catalog|categories|category|products)(/|$)", path))


def _discover_from_links(ctx: JobContext, mode: str, limit_needed: int) -> list[str]:
    base = ctx.store_url
    seeds = [base + "/"]
    if mode == "shopify":
        seeds.append(base + "/collections/all")
    elif mode == "woocommerce":
        seeds.extend([base + "/shop/", base + "/store/"])
    else:
        seeds.extend([base + "/shop/", base + "/products"])

    queue: deque[str] = deque(seeds)
    visited: set[str] = set()
    listings_checked = 0
    product_urls: list[str] = []

    while queue and len(product_urls) < limit_needed and listings_checked < 9 and len(visited) < 14:
        ctx.check_cancel()
        page_url = queue.popleft()
        if page_url in visited or not _same_site(page_url, base):
            continue
        visited.add(page_url)
        if not ctx.fetcher.allowed(page_url):
            continue
        try:
            response = ctx.fetcher.get(page_url)
        except JobCancelled:
            raise
        except ScrapeError as exc:
            ctx.log("debug", f"Listing page not available ({page_url}): {exc}")
            continue
        content_type = response.headers.get("content-type", "").lower()
        if "html" not in content_type and "<html" not in response.text[:1000].lower():
            continue
        listings_checked += 1
        try:
            soup = BeautifulSoup(response.text, "lxml")
        except Exception:
            continue
        for anchor in soup.find_all("a", href=True):
            href = anchor.get("href")
            if not isinstance(href, str) or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            absolute = urldefrag(urljoin(str(response.url), href))[0]
            if not absolute.startswith(("http://", "https://")) or not _same_site(absolute, base):
                continue
            if _is_product_url(absolute, mode, False):
                if absolute not in product_urls:
                    product_urls.append(absolute)
            elif _is_listing_candidate(absolute, base, mode):
                if absolute not in visited and absolute not in queue:
                    queue.append(absolute)
            if len(product_urls) >= limit_needed:
                break
        ctx.progress(
            processed=0,
            total=None,
            phase="discover",
            unit="pages",
            message=f"Scanning storefront listings… {listings_checked} pages checked · {len(product_urls)} product links found",
        )
    return _dedupe_urls(product_urls)[:limit_needed]


def discover_product_urls(ctx: JobContext, mode: str, limit_needed: int) -> tuple[list[str], str]:
    ctx.progress(
        processed=0,
        total=None,
        phase="discover",
        unit="pages",
        message="Discovering product URLs from the store's sitemaps…",
    )
    urls = _discover_from_sitemaps(ctx, mode, limit_needed)
    source = "sitemap"
    if not urls:
        ctx.warn(
            "No product sitemap could be used. Falling back to homepage link discovery — results may be incomplete."
        )
        urls = _discover_from_links(ctx, mode, limit_needed)
        source = "links"
    return urls, source


def scrape_html(ctx: JobContext) -> None:
    mode = ctx.platform if ctx.platform in ("woocommerce", "shopify") else "generic"
    if ctx.max_products:
        multiplier = 1 if ctx.include_out_of_stock else 2
        limit_needed = min(MAX_URLS, max(1, ctx.max_products * multiplier))
    else:
        limit_needed = MAX_URLS

    urls, discovery_source = discover_product_urls(ctx, mode, limit_needed)
    if not urls:
        raise ScrapeError(
            "No product pages could be discovered for this store. Its sitemap may be missing, disabled, "
            "or use unusual product URLs. Try another store URL or select a different platform."
        )

    total = len(urls)
    ctx.info(
        f"Discovered {total} product URL{'s' if total != 1 else ''} via {discovery_source}. "
        "Product pages will be crawled politely one at a time."
    )
    ctx.progress(
        processed=0,
        total=total,
        phase="crawl",
        unit="pages",
        message=f"Scraping product pages · 0/{total}",
    )

    processed = 0
    failures = 0
    skipped = 0
    last_failure = ""

    for page_url in urls:
        ctx.check_cancel()
        processed += 1
        try:
            response = ctx.fetcher.get(page_url)
            html_text = response.text
            final_url = str(response.url)
            if len(html_text) > 15_000_000:
                raise ScrapeError("product page is too large to parse safely")
            product = parse_html_product(
                html_text,
                final_url,
                platform=mode,
                default_currency=ctx.currency,
            )
            if product is not None:
                ctx.emit(product)
            else:
                skipped += 1
                ctx.log("debug", f"No structured product data recognised on {page_url}; skipped.")
        except JobCancelled:
            raise
        except RobotsDisallowed as exc:
            skipped += 1
            ctx.log("debug", f"Skipped (robots.txt): {exc}")
        except ScrapeError as exc:
            failures += 1
            last_failure = str(exc)
            ctx.log("debug", f"Page failed ({page_url}): {exc}")
        except Exception as exc:
            failures += 1
            last_failure = str(exc)
            ctx.log("debug", f"Could not parse {page_url}: {exc}")

        ctx.progress(
            processed=processed,
            total=total,
            phase="crawl",
            unit="pages",
            message=f"Scraping product pages · {processed}/{total} · {ctx.found} products collected",
        )
        if ctx.max_products and ctx.found >= ctx.max_products:
            break

    if failures:
        ctx.warn(
            f"{failures} product page(s) failed to load (last error: {last_failure[:180]})."
        )
    if skipped:
        ctx.warn(
            f"Skipped {skipped} URL(s) that did not expose recognisable product data or were disallowed."
        )
    if ctx.found == 0 and failures:
        raise ScrapeError(last_failure or "Every product page failed to load.")
