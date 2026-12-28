"""Shopify engine — uses the storefront's public /products.json catalog feed."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from ..common import (
    ScrapeError,
    clean_text,
    dedupe_strings,
    html_to_text,
    money_round,
    to_float,
    to_int,
    utc_now,
)
from .context import JobContext

PAGE_SIZE = 250
MAX_PAGES = 400


def _split_tags(raw_tags: Any) -> list[str]:
    if isinstance(raw_tags, list):
        return dedupe_strings(str(t) for t in raw_tags)
    if isinstance(raw_tags, str):
        return dedupe_strings(raw_tags.split(","))
    return []


def normalize_shopify_product(
    raw: dict[str, Any],
    store_url: str,
    currency: str = "",
) -> dict[str, Any] | None:
    """Convert a Shopify products.json product into Cartograph's unified schema."""
    if not isinstance(raw, dict) or raw.get("id") is None:
        return None
    source_id = str(raw["id"])
    title = clean_text(raw.get("title")) or f"Shopify product {source_id}"
    handle = clean_text(raw.get("handle"))
    product_url = f"{store_url}/products/{quote(handle, safe='-._~')}" if handle else store_url

    raw_options = [o for o in (raw.get("options") or []) if isinstance(o, dict)]
    raw_options.sort(key=lambda o: (to_int(o.get("position")) or 0))
    option_names = [clean_text(o.get("name")) for o in raw_options]
    options: list[dict[str, Any]] = []
    for index, raw_option in enumerate(raw_options):
        name = option_names[index] or f"Option {index + 1}"
        values = dedupe_strings(str(v) for v in (raw_option.get("values") or []) if v is not None)
        if name and values:
            options.append({"name": name, "values": values})

    variants: list[dict[str, Any]] = []
    for index, raw_variant in enumerate(raw.get("variants") or []):
        if not isinstance(raw_variant, dict):
            continue
        price = money_round(to_float(raw_variant.get("price")))
        compare_at = money_round(to_float(raw_variant.get("compare_at_price")))
        regular = price
        if price is not None and compare_at is not None and compare_at > price:
            regular = compare_at
        on_sale = bool(price is not None and regular is not None and regular > price)

        variant_options: dict[str, str] = {}
        for position in range(3):
            value = raw_variant.get(f"option{position + 1}")
            if value is None or clean_text(value) == "":
                continue
            name = option_names[position] if position < len(option_names) and option_names[position] else f"Option {position + 1}"
            variant_options[name] = clean_text(value)
        if not variant_options and len(raw.get("variants") or []) == 1:
            title_value = clean_text(raw_variant.get("title")) or "Default Title"
        else:
            title_value = clean_text(raw_variant.get("title")) or " / ".join(variant_options.values()) or "Default"

        featured = raw_variant.get("featured_image")
        if isinstance(featured, dict):
            featured = featured.get("src")
        in_stock = bool(raw_variant.get("available"))
        grams = to_float(raw_variant.get("grams"))
        variant_weight = money_round(grams, 2) if grams is not None else None

        variants.append(
            {
                "id": str(raw_variant.get("id") or f"{source_id}-v{index + 1}"),
                "title": title_value,
                "sku": clean_text(raw_variant.get("sku")),
                "gtin": clean_text(raw_variant.get("barcode")),
                "price": price,
                "regular_price": regular,
                "sale_price": price if on_sale else None,
                "on_sale": on_sale,
                "in_stock": in_stock,
                "stock_status": "in_stock" if in_stock else "out_of_stock",
                "stock_quantity": None,
                "options": variant_options,
                "weight": variant_weight,
                "weight_unit": "g" if variant_weight is not None else None,
                "dimensions": None,
                "image": clean_text(featured) or None,
                "position": to_int(raw_variant.get("position")) or index + 1,
            }
        )

    priced = [v for v in variants if isinstance(v.get("price"), (int, float))]
    if priced:
        cheapest = min(priced, key=lambda v: v["price"])
        price = cheapest["price"]
        regular_price = cheapest["regular_price"] if cheapest["regular_price"] is not None else price
        sale_price = cheapest["sale_price"]
        on_sale = bool(cheapest["on_sale"])
        price_max = max(v["price"] for v in priced)
    else:
        price = regular_price = sale_price = price_max = None
        on_sale = False

    images: list[dict[str, Any]] = []
    seen_src: set[str] = set()
    raw_images = [i for i in (raw.get("images") or []) if isinstance(i, dict)]
    raw_images.sort(key=lambda i: (to_int(i.get("position")) or 0))
    for index, image in enumerate(raw_images):
        src = clean_text(image.get("src"))
        if not src or src in seen_src:
            continue
        seen_src.add(src)
        images.append(
            {
                "id": str(image.get("id") or f"{source_id}-img{index + 1}"),
                "src": src,
                "alt": clean_text(image.get("alt")) or title,
                "position": to_int(image.get("position")) or index + 1,
                "width": to_int(image.get("width")),
                "height": to_int(image.get("height")),
                "variant_ids": [str(v) for v in (image.get("variant_ids") or [])],
            }
        )

    featured_image = images[0]["src"] if images else next((v["image"] for v in variants if v.get("image")), None)
    if not images and featured_image:
        images.append(
            {
                "id": f"{source_id}-img1",
                "src": featured_image,
                "alt": title,
                "position": 1,
                "width": None,
                "height": None,
                "variant_ids": [],
            }
        )

    body_html = raw.get("body_html") or ""
    product_type = clean_text(raw.get("product_type"))
    vendor = clean_text(raw.get("vendor"))
    tags = _split_tags(raw.get("tags"))
    in_stock = any(v["in_stock"] for v in variants) if variants else None
    primary_sku = next((v["sku"] for v in variants if v.get("sku")), "")
    primary_gtin = next((v["gtin"] for v in variants if v.get("gtin")), "")
    first_weight = next((v["weight"] for v in variants if v.get("weight") is not None), None)

    return {
        "id": source_id,
        "platform": "shopify",
        "title": title,
        "handle": handle,
        "product_url": product_url,
        "description_html": body_html if isinstance(body_html, str) else "",
        "description": html_to_text(body_html),
        "short_description": "",
        "vendor": vendor,
        "brand": vendor,
        "product_type": product_type,
        "categories": [product_type] if product_type else [],
        "tags": tags,
        "sku": primary_sku,
        "gtin": primary_gtin,
        "price": price,
        "price_max": price_max,
        "regular_price": regular_price,
        "sale_price": sale_price,
        "currency": (currency or "").upper(),
        "on_sale": bool(on_sale),
        "in_stock": in_stock,
        "stock_status": "in_stock" if in_stock else ("out_of_stock" if in_stock is False else "unknown"),
        "stock_quantity": None,
        "total_sales": None,
        "rating": None,
        "review_count": None,
        "featured": False,
        "options": options,
        "variants": variants,
        "attributes": [],
        "images": images,
        "featured_image": featured_image,
        "weight": first_weight,
        "weight_unit": "g" if first_weight is not None else None,
        "dimensions": None,
        "created_at": raw.get("created_at"),
        "updated_at": raw.get("updated_at"),
        "published_at": raw.get("published_at"),
        "scraped_at": utc_now(),
        "extra": {},
        "source": {"platform": "shopify", "method": "products_json"},
    }


def scrape_shopify(ctx: JobContext) -> None:
    base = ctx.store_url
    endpoint = base + "/products.json"
    estimated = ctx.detection.get("estimated_products")
    if ctx.max_products:
        target_total: int | None = min(estimated, ctx.max_products) if isinstance(estimated, int) and estimated > 0 else ctx.max_products
    else:
        target_total = estimated if isinstance(estimated, int) and estimated > 0 else None

    ctx.progress(0, total=target_total, phase="catalog", unit="products", message="Fetching catalog from the Shopify products feed…")
    page = 1
    raw_processed = 0
    previous_page_first_id: str | None = None
    # Keep the page size fixed across requests: changing `limit` between pages
    # shifts Shopify's offset pagination and would skip or repeat records.
    request_limit = min(PAGE_SIZE, ctx.max_products) if ctx.max_products else PAGE_SIZE
    request_limit = max(1, request_limit)

    while page <= MAX_PAGES:
        ctx.check_cancel()
        if ctx.max_products and ctx.found >= ctx.max_products:
            break
        data = ctx.fetcher.get_json(endpoint, params={"limit": request_limit, "page": page})
        if not isinstance(data, dict) or not isinstance(data.get("products"), list):
            raise ScrapeError(
                "Shopify returned an unexpected catalog response. The store may be password-protected or the feed may be disabled."
            )
        products = data["products"]
        if not products:
            break

        first_id = str(products[0].get("id")) if isinstance(products[0], dict) else None
        if page > 1 and first_id and first_id == previous_page_first_id:
            ctx.warn("Shopify returned the same page repeatedly; stopping pagination to avoid duplicates.")
            break
        previous_page_first_id = first_id

        for raw in products:
            ctx.check_cancel()
            raw_processed += 1
            try:
                product = normalize_shopify_product(raw, base, ctx.currency)
            except Exception as exc:  # one bad record should not kill the job
                ctx.warn(f"Skipped a malformed product record (#{raw_processed}): {exc}")
                product = None
            if product is not None:
                ctx.emit(product)
            ctx.progress(
                processed=raw_processed,
                total=target_total,
                phase="catalog",
                unit="products",
                message=f"Reading Shopify catalog page {page} · {ctx.found} products collected",
            )
            if ctx.max_products and ctx.found >= ctx.max_products:
                break

        if ctx.max_products and ctx.found >= ctx.max_products:
            break
        if len(products) < request_limit:
            break
        page += 1

    if page > MAX_PAGES:
        ctx.warn(f"Stopped after {MAX_PAGES} catalog pages as a safety limit.")
