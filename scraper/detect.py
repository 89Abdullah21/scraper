"""Platform detection for Shopify, WooCommerce and generic storefronts."""

from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .common import (
    DEFAULT_USER_AGENT,
    PLATFORM_LABELS,
    BlockedError,
    JobCancelled,
    RobotsDisallowed,
    ScrapeError,
    clean_text,
    domain_from_url,
    normalize_url,
    store_origin,
    to_int,
)
from .http import HttpFetcher

LogFn = Callable[[str, str], None]

VALID_PLATFORMS = ("auto", "shopify", "woocommerce", "generic")


def _extract_store_name(html: str, page_url: str, domain: str) -> str:
    if not html:
        return ""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return ""
    candidates: list[str] = []
    for selector in (
        'meta[property="og:site_name"]',
        'meta[name="og:site_name"]',
        'meta[name="application-name"]',
        'meta[name="apple-mobile-web-app-title"]',
    ):
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            candidates.append(clean_text(tag.get("content")))
    title_tag = soup.find("title")
    if title_tag:
        title = clean_text(title_tag.get_text(" ", strip=True))
        if title:
            parts = [p.strip() for p in re.split(r"\s+[|\-–—·•:]\s+", title) if p.strip()]
            path = urlsplit(page_url).path.strip("/")
            if len(parts) > 1:
                # For product pages the store name is usually the last segment;
                # for the homepage it is usually the first.
                candidates.append(parts[-1] if path else parts[0])
            else:
                candidates.append(parts[0])
    for candidate in candidates:
        if candidate and len(candidate) >= 2 and candidate.lower() not in ("home", "shop", "store"):
            return candidate[:80]
    return domain


def _shopify_signals(html: str, headers: Any) -> tuple[bool, int]:
    score = 0
    lower = (html or "").lower()
    if "cdn.shopify.com" in lower:
        score += 2
    if "shopify.theme" in lower or "shopify-section" in lower:
        score += 2
    if "/cdn/shop/" in lower:
        score += 1
    if "myshopify.com" in lower:
        score += 1
    if "shopify-buy" in lower or "shopify_pay" in lower:
        score += 1
    header_blob = ""
    for key in ("x-shopid", "x-shopify-stage", "powered-by", "x-shopify-shop-api-call-limit"):
        try:
            header_blob += " " + (headers.get(key, "") or "")
        except Exception:
            pass
    header_blob = header_blob.lower()
    if "shopify" in header_blob:
        score += 3
    return score >= 2, score


def _woo_signals(html: str, headers: Any) -> tuple[bool, int]:
    score = 0
    lower = (html or "").lower()
    strong_markers = (
        "wp-content/plugins/woocommerce",
        "wp-json/wc/store",
        "wc-block-",
        "woocommerce-product-gallery",
        "woocommerce-tabs",
        "class=\"woocommerce",
        "woocommerce-page",
        "wp-block-woocommerce",
        "add_to_cart_button",
        "wc_add_to_cart",
    )
    for marker in strong_markers:
        if marker in lower:
            score += 3 if marker.startswith("wp-content/plugins") else 2
    if "woocommerce" in lower and "wp-content" in lower:
        score += 2
    if "/product/" in lower and "wp-content" in lower:
        score += 1
    if "wp-content/themes" in lower and "woocommerce" in lower:
        score += 1
    return score >= 2, score


def _reason_from_status(status: int) -> str:
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "blocked"
    if status in (404, 410):
        return "not_found"
    if status >= 500:
        return "server_error"
    return f"http_{status}"


def _probe_shopify(fetcher: HttpFetcher, base: str) -> dict[str, Any]:
    api_url = base + "/products.json"
    probe_url = api_url + "?limit=1"
    if fetcher.respect_robots and not fetcher.allowed(probe_url):
        return {"ok": False, "reason": "robots"}
    try:
        response = fetcher._request_raw(
            "GET",
            api_url,
            params={"limit": 1},
            retries=0,
            timeout=min(15.0, fetcher.timeout),
            allow_status={401, 403, 404, 410, 429, 430, 500, 502, 503, 504},
            respect_robots_override=False,
        )
    except JobCancelled:
        raise
    except ScrapeError as exc:
        return {"ok": False, "reason": "error", "detail": str(exc)}
    if response.status_code != 200:
        return {"ok": False, "reason": _reason_from_status(response.status_code), "status": response.status_code}
    try:
        payload = response.json()
    except ValueError:
        return {"ok": False, "reason": "not_json"}
    if not isinstance(payload, dict) or not isinstance(payload.get("products"), list):
        return {"ok": False, "reason": "not_shopify"}

    info: dict[str, Any] = {"ok": True, "reason": "ok", "meta": {}}
    meta_url = base + "/meta.json"
    if not fetcher.respect_robots or fetcher.allowed(meta_url):
        try:
            meta_resp = fetcher._request_raw(
                "GET",
                meta_url,
                retries=0,
                timeout=min(12.0, fetcher.timeout),
                allow_status={401, 403, 404, 410, 429, 500, 502, 503, 504},
                respect_robots_override=False,
            )
            if meta_resp.status_code == 200:
                meta = meta_resp.json()
                if isinstance(meta, dict):
                    info["meta"] = meta
        except JobCancelled:
            raise
        except Exception:
            pass
    return info


def _probe_woocommerce(fetcher: HttpFetcher, base: str) -> dict[str, Any]:
    api_url = base + "/wp-json/wc/store/v1/products"
    probe_url = api_url + "?per_page=1"
    if fetcher.respect_robots and not fetcher.allowed(probe_url):
        return {"ok": False, "reason": "robots"}
    try:
        response = fetcher._request_raw(
            "GET",
            api_url,
            params={"per_page": 1},
            retries=0,
            timeout=min(15.0, fetcher.timeout),
            allow_status={400, 401, 403, 404, 410, 429, 500, 502, 503, 504},
            respect_robots_override=False,
        )
    except JobCancelled:
        raise
    except ScrapeError as exc:
        return {"ok": False, "reason": "error", "detail": str(exc)}
    if response.status_code != 200:
        return {"ok": False, "reason": _reason_from_status(response.status_code), "status": response.status_code}
    try:
        payload = response.json()
    except ValueError:
        return {"ok": False, "reason": "not_json"}
    if not isinstance(payload, list):
        return {"ok": False, "reason": "not_woocommerce"}
    total = to_int(response.headers.get("x-wp-total"))
    currency = ""
    if payload and isinstance(payload[0], dict):
        prices = payload[0].get("prices")
        if isinstance(prices, dict):
            currency = clean_text(prices.get("currency_code"))
        if not currency:
            currency = clean_text(payload[0].get("currency"))
    return {"ok": True, "reason": "ok", "total": total, "currency": currency}


def _fetch_landing_page(
    fetcher: HttpFetcher, url: str, base: str, respect_robots: bool
) -> dict[str, Any]:
    """Fetch the supplied URL (falling back to the homepage) for platform clues."""
    result: dict[str, Any] = {
        "html": "",
        "headers": {},
        "final_url": url,
        "error": None,
        "error_kind": None,
        "robots_denied": False,
    }
    candidates = [url]
    if urlsplit(url).path not in ("", "/"):
        candidates.append(base + "/")
    for candidate in candidates:
        if respect_robots and not fetcher.allowed(candidate):
            result["robots_denied"] = True
            result["error"] = "robots.txt disallows this page for automated crawlers."
            result["error_kind"] = "robots"
            continue
        try:
            response = fetcher._request_raw(
                "GET",
                candidate,
                retries=0,
                timeout=min(15.0, fetcher.timeout),
                allow_status={401, 403, 404, 410, 429, 430, 500, 502, 503, 504},
                respect_robots_override=False,
            )
        except JobCancelled:
            raise
        except ScrapeError as exc:
            result["error"] = str(exc)
            result["error_kind"] = "network"
            continue
        if response.status_code == 200:
            content_type = response.headers.get("content-type", "")
            if "html" in content_type.lower() or "<html" in response.text[:2000].lower():
                result["html"] = response.text
                result["headers"] = response.headers
                result["final_url"] = str(response.url)
                result["error"] = None
                result["error_kind"] = None
                result["robots_denied"] = False
                return result
            result["error"] = "The URL did not return an HTML page."
            result["error_kind"] = "not_html"
            continue
        result["error"] = _reason_from_status(response.status_code)
        result["error_kind"] = "http"
        result["status"] = response.status_code
        if response.status_code in (404, 410) and candidate != base + "/":
            continue
        # 401/403/429: keep the most useful message and stop trying.
        if response.status_code != 200 and candidate != base + "/" and response.status_code not in (404, 410):
            continue
        break
    return result


def _exception_message(platform: str, reason: str) -> str:
    label = PLATFORM_LABELS.get(platform, platform)
    if reason == "robots":
        return f"{label} could not be checked because robots.txt disallows the catalog endpoint."
    if reason == "rate_limited":
        return (
            f"{label}'s public catalog endpoint is rate-limiting this network (HTTP 429). "
            "Wait a few minutes, increase the crawl delay, or try again from another network."
        )
    if reason == "blocked":
        return f"{label}'s public catalog endpoint is blocked (HTTP 403), likely by bot protection."
    return f"Could not reach the store to detect its platform ({reason})."


def detect_store(
    input_url: str,
    platform: str = "auto",
    respect_robots: bool = True,
    user_agent: str | None = None,
    log: LogFn | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Detect which engine a store needs and which catalog method is available."""
    url = normalize_url(input_url)
    platform = platform if platform in VALID_PLATFORMS else "auto"
    base = store_origin(url)
    domain = domain_from_url(url)
    logger: LogFn = log or (lambda level, message: None)

    fetcher = HttpFetcher(
        user_agent=user_agent or DEFAULT_USER_AGENT,
        delay=0.0,
        respect_robots=respect_robots,
        timeout=timeout,
        max_retries=0,
        log=logger,
    )

    notes: list[str] = []
    warnings: list[str] = []

    try:
        logger("info", f"Analyzing {domain}…")
        page = _fetch_landing_page(fetcher, url, base, respect_robots)
        html = page["html"]
        headers = page["headers"]
        final_url = page["final_url"]
        input_is_root = urlsplit(url).path in ("", "/")

        shopify_hint, shopify_score = _shopify_signals(html, headers)
        woo_hint, woo_score = _woo_signals(html, headers)
        store_name = _extract_store_name(html, final_url, domain)

        if page["error_kind"] == "robots":
            warnings.append("robots.txt disallows the page itself; platform detection relied on public API probes.")
        elif page["error_kind"] == "http":
            warnings.append(
                f"The landing page returned HTTP {page.get('status', 'error')}; the store may have bot protection."
            )
        elif page["error_kind"] == "network":
            warnings.append(page["error"] or "The landing page could not be fetched.")

        platform_result = platform
        method = "html"
        confidence = "low"
        currency = ""
        estimated_products: int | None = None
        shopify_probe: dict[str, Any] | None = None
        woo_probe: dict[str, Any] | None = None

        def try_shopify() -> dict[str, Any]:
            nonlocal shopify_probe
            if shopify_probe is None:
                shopify_probe = _probe_shopify(fetcher, base)
            return shopify_probe

        def try_woo() -> dict[str, Any]:
            nonlocal woo_probe
            if woo_probe is None:
                woo_probe = _probe_woocommerce(fetcher, base)
            return woo_probe

        def apply_shopify_success(probe: dict[str, Any]) -> None:
            nonlocal method, confidence, currency, estimated_products, store_name
            method = "products_json"
            confidence = "high"
            meta = probe.get("meta") or {}
            if meta.get("currency"):
                currency = clean_text(meta.get("currency"))
            if meta.get("name"):
                store_name = clean_text(meta.get("name")) or store_name
            count = to_int(meta.get("published_products_count"))
            if count is not None and count >= 0:
                estimated_products = count

        def apply_woo_success(probe: dict[str, Any]) -> None:
            nonlocal method, confidence, currency, estimated_products
            method = "store_api"
            confidence = "high"
            if probe.get("currency"):
                currency = clean_text(probe["currency"])
            if probe.get("total") is not None:
                estimated_products = probe["total"]

        if platform == "shopify":
            probe = try_shopify()
            if probe["ok"]:
                apply_shopify_success(probe)
                notes.append("Using the store's public Shopify products JSON feed.")
            else:
                method = "html"
                confidence = "medium" if shopify_hint else "low"
                if probe["reason"] == "robots":
                    notes.append(
                        "robots.txt disallows products.json, so Cartograph will use a respectful HTML crawl via the product sitemap."
                    )
                else:
                    warnings.append(
                        "Shopify's products.json feed was unavailable "
                        f"({probe['reason'].replace('_', ' ')}); falling back to an HTML crawl (slower, best effort)."
                    )
            if not store_name:
                store_name = domain

        elif platform == "woocommerce":
            probe = try_woo()
            if probe["ok"]:
                apply_woo_success(probe)
                notes.append("Using the store's public WooCommerce Store API.")
            else:
                method = "html"
                confidence = "medium" if woo_hint else "low"
                if probe["reason"] == "robots":
                    notes.append(
                        "robots.txt disallows /wp-json/, so Cartograph will use a respectful HTML crawl via product sitemaps instead of the Store API."
                    )
                else:
                    warnings.append(
                        "The WooCommerce Store API was unavailable "
                        f"({probe['reason'].replace('_', ' ')}); falling back to an HTML crawl via product sitemaps."
                    )

        elif platform == "generic":
            method = "html"
            confidence = "medium" if (shopify_hint or woo_hint) else "low"
            notes.append("Generic HTML engine selected: reads JSON-LD, microdata and Open Graph product data.")

        else:  # auto
            order: list[str] = []
            if shopify_hint and not woo_hint:
                order = ["shopify", "woocommerce"]
            elif woo_hint and not shopify_hint:
                order = ["woocommerce", "shopify"]
            elif shopify_hint and woo_hint:
                order = ["woocommerce", "shopify"] if woo_score > shopify_score else ["shopify", "woocommerce"]
            else:
                order = ["shopify", "woocommerce"]

            detected: str | None = None
            for candidate in order:
                if candidate == "shopify":
                    probe = try_shopify()
                    if probe["ok"]:
                        detected = "shopify"
                        apply_shopify_success(probe)
                        break
                else:
                    probe = try_woo()
                    if probe["ok"]:
                        detected = "woocommerce"
                        apply_woo_success(probe)
                        break

            if detected == "shopify":
                platform_result = "shopify"
                notes.append("Shopify detected — using the public products.json catalog feed.")
            elif detected == "woocommerce":
                platform_result = "woocommerce"
                notes.append("WooCommerce detected — using the public Store API.")
            elif shopify_hint:
                platform_result = "shopify"
                method = "html"
                confidence = "high" if shopify_score >= 4 else "medium"
            elif woo_hint:
                platform_result = "woocommerce"
                method = "html"
                confidence = "high" if woo_score >= 4 else "medium"
            else:
                platform_result = "generic"
                method = "html"
                confidence = "low"
                notes.append(
                    "No Shopify or WooCommerce signals were found. Cartograph will try a best-effort generic JSON-LD / microdata crawl."
                )

            if platform_result == "woocommerce" and method == "html":
                probe = woo_probe or {}
                if probe.get("reason") == "robots":
                    notes.append(
                        "robots.txt disallows /wp-json/, so Cartograph will crawl product pages via the product sitemap instead of calling the Store API."
                    )
                elif probe and not probe.get("ok"):
                    notes.append(
                        "The WooCommerce Store API was not available "
                        f"({str(probe.get('reason', 'unavailable')).replace('_', ' ')}); using the HTML crawler via product sitemaps."
                    )
            elif platform_result == "shopify" and method == "html":
                probe = shopify_probe or {}
                if probe.get("reason") == "robots":
                    notes.append(
                        "robots.txt disallows products.json, so Cartograph will crawl product pages via the Shopify product sitemap instead."
                    )
                elif probe and not probe.get("ok"):
                    warnings.append(
                        "Shopify's fast products.json feed was unavailable "
                        f"({str(probe.get('reason', 'unavailable')).replace('_', ' ')}); an HTML crawl via the product sitemap will be used instead. It is slower and may miss variant-level data."
                    )
                elif not probe:
                    warnings.append(
                        "The Shopify products.json probe was skipped; an HTML crawl via the product sitemap will be used instead."
                    )
            elif platform_result == "generic":
                if shopify_probe and not shopify_probe.get("ok") and shopify_probe.get("reason") not in ("not_found", "not_shopify", "not_json"):
                    logger("debug", f"Shopify probe: {shopify_probe.get('reason')}")
                if woo_probe and not woo_probe.get("ok") and woo_probe.get("reason") not in ("not_found", "not_woocommerce", "not_json"):
                    logger("debug", f"WooCommerce probe: {woo_probe.get('reason')}")

        # If every request failed and there is nothing to go on, fail clearly.
        if not html:
            primary_probe = shopify_probe if platform_result == "shopify" else woo_probe
            probe_ok = bool(primary_probe and primary_probe.get("ok"))
            if platform_result == "generic" or not probe_ok:
                if page["error_kind"] == "robots":
                    raise RobotsDisallowed(
                        "robots.txt disallows the page and no public catalog API could be checked. "
                        "Try again without 'Respect robots.txt' only if you have permission."
                    )
                if primary_probe and not probe_ok and primary_probe.get("reason") not in ("not_found", "not_shopify", "not_woocommerce", "not_json"):
                    reason = str(primary_probe.get("reason", "error"))
                    if reason == "error" and page["error_kind"] == "network":
                        reason = "network_error"
                    raise ScrapeError(_exception_message(platform_result, reason))
                if page["error_kind"] == "network":
                    raise ScrapeError(page["error"] or f"Could not reach {domain}.")
                raise ScrapeError(
                    f"Could not analyze {domain}: the landing page could not be loaded "
                    f"({page['error'] or 'unknown error'})."
                )

        logger(
            "info",
            f"Platform: {PLATFORM_LABELS.get(platform_result, platform_result)}"
            + (f" · method: {method}" if method != "html" else " · method: HTML crawl"),
        )

        return {
            "input_url": url,
            "store_url": base,
            "domain": domain,
            "platform": platform_result,
            "platform_label": PLATFORM_LABELS.get(platform_result, platform_result),
            "requested_platform": platform,
            "confidence": confidence,
            "method": method,
            "store_name": store_name or domain,
            "currency": currency,
            "estimated_products": estimated_products,
            "signals": {
                "shopify": bool(shopify_hint),
                "woocommerce": bool(woo_hint),
                "landing_page_loaded": bool(html),
            },
            "notes": notes,
            "warnings": warnings,
        }
    finally:
        fetcher.close()
