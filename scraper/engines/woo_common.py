"""Shared WooCommerce parsing helpers for Store API and HTML engines."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any

from bs4 import BeautifulSoup

from ..common import (
    clean_text,
    dedupe_strings,
    html_to_text,
    minor_to_major,
    money_round,
    slugify,
    to_float,
    to_int,
    utc_now,
)


# --------------------------------------------------------------------------- prices
def extract_woo_price_info(raw: dict[str, Any], default_currency: str = "") -> dict[str, Any]:
    """Read prices from either the modern `prices` object or legacy top-level fields."""
    prices = raw.get("prices") if isinstance(raw.get("prices"), dict) else None
    if prices and prices.get("price") is not None:
        unit = to_int(prices.get("currency_minor_unit"))
        price = minor_to_major(prices.get("price"), unit)
        regular = minor_to_major(prices.get("regular_price"), unit)
        sale = minor_to_major(prices.get("sale_price"), unit)
        currency = clean_text(prices.get("currency_code")) or clean_text(default_currency)
        if regular is None:
            regular = price
        on_sale = bool(raw.get("on_sale")) or bool(
            price is not None and regular is not None and regular > price
        )
        if on_sale and sale is None:
            sale = price
        price_range = prices.get("price_range") or raw.get("price_range")
        price_min = price
        price_max = price
        if isinstance(price_range, dict):
            low = minor_to_major(price_range.get("min_amount"), unit)
            high = minor_to_major(price_range.get("max_amount"), unit)
            if low is not None:
                price_min = low
            if high is not None:
                price_max = high
        if price_min is None:
            price_min = price
        if price_max is None:
            price_max = price_min
        return {
            "price": price,
            "price_min": price_min,
            "price_max": price_max,
            "regular_price": regular,
            "sale_price": sale if on_sale else None,
            "on_sale": on_sale,
            "currency": currency.upper(),
        }

    # Legacy Store API shape: top-level decimal strings.
    price = money_round(to_float(raw.get("price")))
    regular = money_round(to_float(raw.get("regular_price")))
    sale = money_round(to_float(raw.get("sale_price")))
    if regular is None:
        regular = price
    on_sale = bool(raw.get("on_sale")) or bool(
        price is not None and regular is not None and regular > price
    )
    if on_sale and sale is None:
        sale = price
    price_range = raw.get("price_range") if isinstance(raw.get("price_range"), dict) else {}
    price_min = price
    price_max = price
    if price_range:
        try:
            low = minor_to_major(price_range.get("min_amount"), 2)
            high = minor_to_major(price_range.get("max_amount"), 2)
            if low is not None:
                price_min = low
            if high is not None:
                price_max = high
        except Exception:
            pass
    return {
        "price": price,
        "price_min": price_min,
        "price_max": price_max,
        "regular_price": regular,
        "sale_price": sale if on_sale else None,
        "on_sale": on_sale,
        "currency": (clean_text(raw.get("currency")) or clean_text(default_currency)).upper(),
    }


# ------------------------------------------------------------------- product fields
def _category_names(raw: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for item in raw.get("categories") or []:
        if isinstance(item, dict):
            names.append(clean_text(item.get("name") or item.get("slug")))
        elif isinstance(item, str):
            names.append(clean_text(item))
    return dedupe_strings(names)


def _tag_names(raw: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for item in raw.get("tags") or []:
        if isinstance(item, dict):
            names.append(clean_text(item.get("name") or item.get("slug")))
        elif isinstance(item, str):
            names.append(clean_text(item))
    return dedupe_strings(names)


def _brand_names(raw: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for item in raw.get("brands") or []:
        if isinstance(item, dict):
            names.append(clean_text(item.get("name") or item.get("slug")))
        elif isinstance(item, str):
            names.append(clean_text(item))
    return dedupe_strings(names)


def _images(raw: dict[str, Any], title: str, product_id: str) -> list[dict[str, Any]]:
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw.get("images") or []):
        if not isinstance(item, dict):
            continue
        src = clean_text(item.get("src") or item.get("url"))
        if not src or src in seen:
            continue
        seen.add(src)
        images.append(
            {
                "id": str(item.get("id") or f"{product_id}-img{index + 1}"),
                "src": src,
                "alt": clean_text(item.get("alt")) or title,
                "position": index + 1,
                "width": to_int(item.get("width")),
                "height": to_int(item.get("height")),
                "variant_ids": [],
            }
        )
    return images


def _normalize_attributes(raw_attributes: list[Any]) -> tuple[list[dict[str, Any]], dict[str, tuple[str, list[dict[str, Any]]]]]:
    attributes: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    lookup: dict[str, tuple[str, list[dict[str, Any]]]] = {}

    for item in raw_attributes:
        if not isinstance(item, dict):
            continue
        name = clean_text(item.get("name")) or "Option"
        terms = [t for t in (item.get("terms") or []) if isinstance(t, dict)]
        values = dedupe_strings(
            clean_text(t.get("name") or t.get("slug")) for t in terms
        )
        if not values and item.get("value"):
            values = [clean_text(item.get("value"))]
        key = name.casefold()
        if values and key not in seen_names:
            attributes.append({"name": name, "values": values})
            seen_names.add(key)

        taxonomy = clean_text(item.get("taxonomy"))
        slug = slugify(name)
        lookup_keys = {name.lower(), slug, f"pa_{slug}", f"pa_{name.lower()}"}
        if taxonomy:
            lookup_keys.add(taxonomy.lower())
            if taxonomy.lower().startswith("pa_"):
                lookup_keys.add(taxonomy.lower()[3:])
        for lookup_key in lookup_keys:
            if lookup_key:
                lookup[lookup_key] = (name, terms)

    return attributes, lookup


def _prettify_attr_name(key: str) -> str:
    text = re.sub(r"^attribute_", "", key, flags=re.IGNORECASE)
    text = re.sub(r"^pa_", "", text, flags=re.IGNORECASE)
    words = text.replace("_", " ").replace("-", " ").split()
    return " ".join(w.capitalize() if w.islower() else w for w in words) or "Option"


def resolve_woo_attribute(
    raw_key: str, raw_value: Any, lookup: dict[str, tuple[str, list[dict[str, Any]]]]
) -> tuple[str, str]:
    key = clean_text(raw_key)
    stripped = re.sub(r"^attribute_", "", key, flags=re.IGNORECASE)
    entry = lookup.get(stripped.lower())
    if entry is None:
        entry = lookup.get(re.sub(r"^pa_", "", stripped, flags=re.IGNORECASE).lower())
    if entry is None:
        entry = lookup.get(slugify(stripped))
    if entry is None:
        return _prettify_attr_name(key), clean_text(raw_value) or "Any"

    name, terms = entry
    value = clean_text(raw_value)
    if value == "":
        return name, "Any"
    folded = value.casefold()
    for term in terms:
        term_name = clean_text(term.get("name"))
        term_slug = clean_text(term.get("slug"))
        if folded in (term_name.casefold(), term_slug.casefold()):
            return name, term_name or value
    return name, value


def parse_variation_form(html_text: str) -> list[dict[str, Any]]:
    """Extract WooCommerce's `data-product_variations` JSON from a product page."""
    if not html_text or "data-product_variations" not in html_text:
        return []
    raw_attr: str | None = None
    try:
        soup = BeautifulSoup(html_text, "lxml")
        tag = soup.select_one("form.variations_form[data-product_variations]") or soup.select_one(
            "[data-product_variations]"
        )
        if tag is not None:
            value = tag.get("data-product_variations")
            if isinstance(value, list):
                value = value[0] if value else None
            if isinstance(value, str):
                raw_attr = value
    except Exception:
        raw_attr = None

    if not raw_attr:
        match = re.search(r"data-product_variations=([\"'])(.*?)\1", html_text, re.DOTALL)
        if match:
            raw_attr = html_lib.unescape(match.group(2))
    if not raw_attr:
        return []

    text = raw_attr.strip()
    if not text or text in ("[]", "null", "false"):
        return []
    try:
        data = json.loads(text)
    except ValueError:
        try:
            data = json.loads(html_lib.unescape(text))
        except ValueError:
            return []
    if isinstance(data, dict):
        # A few themes wrap the list in an object.
        for value in data.values():
            if isinstance(value, list):
                data = value
                break
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _api_variation_options(base: dict[str, Any]) -> dict[str, str]:
    options: dict[str, str] = {}
    for attr in base.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        name = clean_text(attr.get("name")) or "Option"
        value = clean_text(attr.get("value")) or "Any"
        options[name] = value
    return options


def _dims_from_raw(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    dims: dict[str, Any] = {}
    for key in ("length", "width", "height"):
        raw_value = value.get(key)
        if raw_value is None or clean_text(raw_value) == "":
            continue
        number = to_float(raw_value)
        dims[key] = money_round(number, 3) if number is not None else clean_text(raw_value)
    return dims or None


def build_woo_variants(
    raw: dict[str, Any],
    parsed_variations: list[dict[str, Any]] | None,
    attr_lookup: dict[str, tuple[str, list[dict[str, Any]]]],
    price_info: dict[str, Any],
    title: str,
    product_id: str,
    image_fallback: str | None,
) -> list[dict[str, Any]]:
    raw_variations = [v for v in (raw.get("variations") or []) if isinstance(v, dict)]
    api_by_id = {str(v.get("id")): v for v in raw_variations if v.get("id") is not None}
    results: list[dict[str, Any]] = []
    used_api_ids: set[str] = set()

    if parsed_variations:
        for index, parsed in enumerate(parsed_variations):
            if not isinstance(parsed, dict):
                continue
            variation_id = str(parsed.get("variation_id") or "")
            base = api_by_id.get(variation_id, {})
            if variation_id:
                used_api_ids.add(variation_id)

            options: dict[str, str] = {}
            parsed_attrs = parsed.get("attributes")
            if isinstance(parsed_attrs, dict):
                for raw_key, raw_value in parsed_attrs.items():
                    label, value = resolve_woo_attribute(str(raw_key), raw_value, attr_lookup)
                    options[label] = value
            if not options and base:
                options = _api_variation_options(base)

            price = money_round(to_float(parsed.get("display_price")))
            regular = money_round(to_float(parsed.get("display_regular_price")))
            if price is not None and (regular is None or regular < price):
                regular = price
            if regular is None:
                regular = price
            on_sale = bool(price is not None and regular is not None and regular > price)

            purchasable = parsed.get("is_purchasable", True)
            active = parsed.get("variation_is_active", True)
            visible = parsed.get("variation_is_visible", True)
            in_stock = bool(parsed.get("is_in_stock")) and bool(purchasable) and bool(active) and bool(visible)

            image = parsed.get("image")
            image_src: str | None = None
            if isinstance(image, dict):
                image_src = clean_text(image.get("full_src") or image.get("url") or image.get("src")) or None
            elif isinstance(image, str):
                image_src = clean_text(image) or None

            gtin = clean_text(parsed.get("global_unique_id") or parsed.get("gtin") or base.get("global_unique_id"))
            sku = clean_text(parsed.get("sku") or base.get("sku"))
            weight = to_float(parsed.get("weight"))
            dimensions = _dims_from_raw(parsed.get("dimensions"))
            option_values = list(options.values())
            variant_title = " / ".join(option_values) if option_values else "Default"

            results.append(
                {
                    "id": variation_id or str(base.get("id") or f"{product_id}-v{index + 1}"),
                    "title": variant_title,
                    "sku": sku,
                    "gtin": gtin,
                    "price": price,
                    "regular_price": regular,
                    "sale_price": price if on_sale else None,
                    "on_sale": on_sale,
                    "in_stock": in_stock,
                    "stock_status": "in_stock" if in_stock else "out_of_stock",
                    "stock_quantity": None,
                    "options": options,
                    "weight": weight,
                    "weight_unit": None,
                    "dimensions": dimensions,
                    "image": image_src or image_fallback,
                    "position": index + 1,
                }
            )

    # Keep any Store API variations missing from the embedded JSON as basic entries.
    for base in raw_variations:
        variation_id = str(base.get("id") or "")
        if not variation_id or variation_id in used_api_ids:
            continue
        options = _api_variation_options(base)
        option_values = list(options.values())
        results.append(
            {
                "id": variation_id,
                "title": " / ".join(option_values) if option_values else "Default",
                "sku": clean_text(base.get("sku")),
                "gtin": clean_text(base.get("global_unique_id") or base.get("gtin")),
                "price": None,
                "regular_price": None,
                "sale_price": None,
                "on_sale": False,
                "in_stock": None,
                "stock_status": "unknown",
                "stock_quantity": None,
                "options": options,
                "weight": None,
                "weight_unit": None,
                "dimensions": None,
                "image": image_fallback,
                "position": len(results) + 1,
            }
        )

    if not results:
        in_stock = bool(raw.get("is_in_stock")) if raw.get("is_in_stock") is not None else None
        results.append(
            {
                "id": f"{product_id}-default",
                "title": "Default",
                "sku": clean_text(raw.get("sku")),
                "gtin": clean_text(raw.get("global_unique_id") or raw.get("gtin")),
                "price": price_info.get("price"),
                "regular_price": price_info.get("regular_price"),
                "sale_price": price_info.get("sale_price"),
                "on_sale": bool(price_info.get("on_sale")),
                "in_stock": in_stock,
                "stock_status": "in_stock" if in_stock else ("out_of_stock" if in_stock is False else "unknown"),
                "stock_quantity": to_int(raw.get("stock_quantity")),
                "options": {},
                "weight": to_float(raw.get("weight")),
                "weight_unit": None,
                "dimensions": _dims_from_raw(raw.get("dimensions")),
                "image": image_fallback,
                "position": 1,
            }
        )

    return results


def normalize_woo_product(
    raw: dict[str, Any],
    store_url: str,
    default_currency: str = "",
    parsed_variations: list[dict[str, Any]] | None = None,
    source_method: str = "store_api",
) -> dict[str, Any] | None:
    """Convert a Store API product (optionally enriched with variation JSON) to our schema."""
    if not isinstance(raw, dict) or raw.get("id") is None:
        return None
    product_id = str(raw["id"])
    title = clean_text(raw.get("name")) or f"WooCommerce product {product_id}"
    handle = clean_text(raw.get("slug"))
    product_url = clean_text(raw.get("permalink")) or store_url
    currency = (clean_text(default_currency) or "").upper()

    price_info = extract_woo_price_info(raw, currency)
    if price_info.get("currency"):
        currency = price_info["currency"]

    description_html = raw.get("description") or ""
    short_html = raw.get("short_description") or ""
    if not isinstance(description_html, str):
        description_html = str(description_html)
    if not isinstance(short_html, str):
        short_html = str(short_html)

    raw_attrs = raw.get("attributes") if isinstance(raw.get("attributes"), list) else []
    attributes, attr_lookup = _normalize_attributes(raw_attrs)
    categories = _category_names(raw)
    tags = _tag_names(raw)
    brands = _brand_names(raw)
    images = _images(raw, title, product_id)
    featured_image = images[0]["src"] if images else None

    variants = build_woo_variants(
        raw,
        parsed_variations,
        attr_lookup,
        price_info,
        title,
        product_id,
        featured_image,
    )

    priced = [v for v in variants if isinstance(v.get("price"), (int, float))]
    if raw.get("type") == "variable" and priced:
        cheapest = min(priced, key=lambda v: v["price"])
        price = cheapest["price"]
        regular_price = cheapest["regular_price"] if cheapest["regular_price"] is not None else price
        sale_price = cheapest["sale_price"]
        on_sale = bool(cheapest["on_sale"])
        price_max = max(v["price"] for v in priced)
        price_min = price
    else:
        price = price_info.get("price")
        price_min = price_info.get("price_min")
        price_max = price_info.get("price_max")
        regular_price = price_info.get("regular_price")
        sale_price = price_info.get("sale_price")
        on_sale = bool(price_info.get("on_sale"))

    # Options for variable products.
    options: list[dict[str, Any]] = []
    seen_option_names: set[str] = set()
    for raw_attr in raw_attrs:
        if not isinstance(raw_attr, dict) or not raw_attr.get("has_variations"):
            continue
        name = clean_text(raw_attr.get("name"))
        terms = [t for t in (raw_attr.get("terms") or []) if isinstance(t, dict)]
        values = dedupe_strings(clean_text(t.get("name") or t.get("slug")) for t in terms)
        key = name.casefold()
        if name and values and key not in seen_option_names:
            options.append({"name": name, "values": values})
            seen_option_names.add(key)
    if not options and raw.get("type") == "variable":
        accumulated: dict[str, list[str]] = {}
        for variant in variants:
            for name, value in (variant.get("options") or {}).items():
                accumulated.setdefault(name, [])
                if value not in accumulated[name]:
                    accumulated[name].append(value)
        options = [{"name": name, "values": values} for name, values in accumulated.items()]

    in_stock_raw = raw.get("is_in_stock")
    in_stock: bool | None = bool(in_stock_raw) if in_stock_raw is not None else None
    on_backorder = bool(raw.get("is_on_backorder"))
    if in_stock is False:
        stock_status = "out_of_stock"
    elif on_backorder:
        stock_status = "on_backorder"
    elif in_stock:
        stock_status = "in_stock"
    else:
        stock_status = "unknown"

    weight = to_float(raw.get("weight"))
    dimensions = _dims_from_raw(raw.get("dimensions"))

    rating = to_float(raw.get("average_rating"))
    if rating is not None:
        rating = round(rating, 2)
    review_count = to_int(raw.get("review_count"))
    total_sales = to_int(raw.get("total_sales"))

    first_variant_sku = next((v["sku"] for v in variants if v.get("sku")), "")
    first_variant_gtin = next((v["gtin"] for v in variants if v.get("gtin")), "")
    sku = clean_text(raw.get("sku")) or first_variant_sku
    gtin = clean_text(raw.get("global_unique_id") or raw.get("gtin")) or first_variant_gtin
    vendor = brands[0] if brands else ""

    product_type = categories[0] if categories else ""
    published_at = raw.get("date_created") or None
    created_at = raw.get("date_created") or None
    updated_at = raw.get("date_modified") or None

    extra: dict[str, Any] = {}
    for key in (
        "type",
        "status",
        "catalog_visibility",
        "featured",
        "total_sales",
        "external_url",
        "button_text",
        "tax_status",
        "tax_class",
        "shipping_required",
        "shipping_taxable",
        "shipping_class",
        "virtual",
        "downloadable",
        "download_limit",
        "download_expiry",
        "manage_stock",
        "backorders",
        "backorders_allowed",
        "backordered",
        "low_stock_remaining",
        "sold_individually",
        "reviews_allowed",
        "has_options",
        "is_purchasable",
        "is_on_backorder",
        "grouped_products",
        "downloads",
        "extensions",
        "add_to_cart",
    ):
        if key in raw and raw[key] not in (None, "", [], {}):
            extra[key] = raw[key]
    if raw.get("price_html"):
        extra["price_html"] = raw["price_html"]
    if raw.get("formatted_weight") and raw["formatted_weight"] != "N/A":
        extra["formatted_weight"] = raw["formatted_weight"]
    if raw.get("formatted_dimensions") and raw["formatted_dimensions"] != "N/A":
        extra["formatted_dimensions"] = raw["formatted_dimensions"]
    if raw.get("stock_availability"):
        extra["stock_availability"] = raw["stock_availability"]

    return {
        "id": product_id,
        "platform": "woocommerce",
        "title": title,
        "handle": handle,
        "product_url": product_url,
        "description_html": description_html,
        "description": html_to_text(description_html),
        "short_description_html": short_html,
        "short_description": html_to_text(short_html),
        "vendor": vendor,
        "brand": vendor,
        "product_type": product_type,
        "categories": categories,
        "tags": tags,
        "sku": sku,
        "gtin": gtin,
        "price": price,
        "price_min": price_min,
        "price_max": price_max,
        "regular_price": regular_price,
        "sale_price": sale_price,
        "currency": currency,
        "on_sale": bool(on_sale),
        "in_stock": in_stock,
        "stock_status": stock_status,
        "stock_quantity": to_int(raw.get("stock_quantity")),
        "total_sales": total_sales,
        "rating": rating,
        "review_count": review_count,
        "featured": bool(raw.get("featured")),
        "options": options,
        "variants": variants,
        "attributes": attributes,
        "images": images,
        "featured_image": featured_image,
        "weight": money_round(weight, 3) if weight is not None else None,
        "weight_unit": None,
        "dimensions": dimensions,
        "created_at": created_at,
        "updated_at": updated_at,
        "published_at": published_at,
        "scraped_at": utc_now(),
        "extra": extra,
        "source": {"platform": "woocommerce", "method": source_method},
    }
