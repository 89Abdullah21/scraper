"""Extract a normalised product from a single HTML product page.

Works in three modes:
* WooCommerce product pages (rich WooCommerce markup + embedded variation JSON)
* Shopify product pages (JSON-LD / Open Graph)
* Generic storefronts (JSON-LD, microdata, Open Graph)
"""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any, Iterable
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from ..common import (
    availability_to_bool,
    clean_text,
    dedupe_strings,
    html_to_text,
    money_round,
    parse_price_text,
    short_hash,
    slugify,
    to_float,
    to_int,
    utc_now,
)
from .woo_common import build_woo_variants, _normalize_attributes, parse_variation_form

OPTION_FIELDS: list[tuple[str, str]] = [
    ("color", "Color"),
    ("size", "Size"),
    ("material", "Material"),
    ("pattern", "Pattern"),
    ("style", "Style"),
    ("model", "Model"),
    ("gender", "Gender"),
    ("ageGroup", "Age group"),
]


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _type_names(value: Any) -> list[str]:
    names: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            names.append(item.rsplit("/", 1)[-1].rsplit("#", 1)[-1].lower())
    return names


def _is_product_node(node: dict[str, Any]) -> bool:
    types = _type_names(node.get("@type"))
    return any(t in ("product", "productgroup", "productmodel") for t in types)


def _walk_jsonld(node: Any) -> Iterable[dict[str, Any]]:
    if isinstance(node, list):
        for item in node:
            yield from _walk_jsonld(item)
    elif isinstance(node, dict):
        yield node
        if "@graph" in node:
            yield from _walk_jsonld(node["@graph"])
        for key in ("mainEntity", "itemListElement", "item"):
            if key in node and isinstance(node[key], (list, dict)):
                yield from _walk_jsonld(node[key])


def _load_jsonld_scripts(soup: BeautifulSoup) -> list[Any]:
    documents: list[Any] = []
    for script in soup.find_all("script"):
        script_type = (script.get("type") or "").lower()
        if "ld+json" not in script_type:
            continue
        raw = script.string if script.string is not None else script.get_text()
        if not raw:
            continue
        text = str(raw).strip()
        # Tolerate CDATA-style wrappers and a trailing semicolon in any combination:
        # "<!-- {...} -->", "{...};", "<![CDATA[ {...} ]]>".
        text = re.sub(r"^\s*<!\[CDATA\[", "", text)
        text = re.sub(r"\]\]>\s*$", "", text).strip()
        text = re.sub(r"^\s*<!--", "", text).strip()
        text = re.sub(r"-->\s*$", "", text).strip()
        text = re.sub(r";\s*$", "", text).strip()
        if not text:
            continue
        parsed = None
        for candidate in (text, html_lib.unescape(text)):
            try:
                parsed = json.loads(candidate)
                break
            except ValueError:
                continue
        if parsed is not None:
            documents.append(parsed)
    return documents


def extract_jsonld_products(soup: BeautifulSoup) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for document in _load_jsonld_scripts(soup):
        for node in _walk_jsonld(document):
            if _is_product_node(node):
                nodes.append(node)

    def score(node: dict[str, Any]) -> int:
        value = 0
        if node.get("name"):
            value += 2
        if node.get("offers"):
            value += 2
        if node.get("hasVariant"):
            value += 4
        if node.get("sku"):
            value += 1
        if node.get("image"):
            value += 1
        return value

    nodes.sort(key=score, reverse=True)
    return nodes


# ------------------------------------------------------------------ JSON-LD parts
def _spec_from_offer(offer: dict[str, Any]) -> dict[str, Any] | None:
    spec = offer.get("priceSpecification")
    if isinstance(spec, dict):
        return spec
    if isinstance(spec, list):
        for item in spec:
            if isinstance(item, dict) and item.get("price") is not None:
                return item
        for item in spec:
            if isinstance(item, dict):
                return item
    return None


def _money(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    number = to_float(value)
    if number is not None:
        return money_round(number)
    return parse_price_text(value)


def _parse_offer(offer: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(offer, dict):
        return None
    types = _type_names(offer.get("@type"))
    currency = clean_text(offer.get("priceCurrency"))
    availability = offer.get("availability")
    if "aggregateoffer" in types:
        low = _money(offer.get("lowPrice"))
        high = _money(offer.get("highPrice"))
        if low is None and high is not None:
            low = high
        return {
            "price": low,
            "price_max": high if high is not None and (low is None or high >= low) else low,
            "currency": currency,
            "availability": availability,
            "valid_until": offer.get("priceValidUntil"),
            "url": offer.get("url"),
        }

    spec = _spec_from_offer(offer)
    price = _money(offer.get("price"))
    if price is None and spec is not None:
        price = _money(spec.get("price"))
    if price is None:
        price = _money(offer.get("lowPrice"))
    high = _money(offer.get("highPrice"))
    if spec is not None and not currency:
        currency = clean_text(spec.get("priceCurrency") or spec.get("currency"))
    return {
        "price": price,
        "price_max": high if high is not None and (price is None or high >= price) else price,
        "currency": currency,
        "availability": availability,
        "valid_until": offer.get("priceValidUntil"),
        "url": offer.get("url"),
    }


def _extract_offers(node: dict[str, Any]) -> dict[str, Any]:
    parsed: list[dict[str, Any]] = []
    for offer in _as_list(node.get("offers")):
        if isinstance(offer, dict):
            result = _parse_offer(offer)
            if result:
                parsed.append(result)
    if not parsed:
        # Some documents nest offers under an AggregateOffer's `offers`.
        for offer in _as_list(node.get("offers")):
            if isinstance(offer, dict):
                for nested in _as_list(offer.get("offers")):
                    if isinstance(nested, dict):
                        result = _parse_offer(nested)
                        if result:
                            parsed.append(result)
    if not parsed:
        return {}

    prices = [p["price"] for p in parsed if p.get("price") is not None]
    price = min(prices) if prices else None
    maxima = [p["price_max"] if p.get("price_max") is not None else p.get("price") for p in parsed]
    maxima = [float(m) for m in maxima if m is not None]
    price_max = max(maxima) if maxima else price
    currency = next((p["currency"] for p in parsed if p.get("currency")), "")
    availability = next((p["availability"] for p in parsed if p.get("availability")), None)
    valid_until = next((p.get("valid_until") for p in parsed if p.get("valid_until")), None)
    return {
        "price": price,
        "price_max": price_max,
        "currency": currency,
        "availability": availability,
        "valid_until": valid_until,
        "offers_count": len(parsed),
    }


def _ld_image_urls(value: Any) -> list[str]:
    urls: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            urls.append(item)
        elif isinstance(item, dict):
            url = item.get("url") or item.get("contentUrl") or item.get("@id")
            if isinstance(url, str):
                urls.append(url)
            elif isinstance(url, list):
                urls.extend(str(u) for u in url if isinstance(u, str))
    return [u for u in (clean_text(u) for u in urls) if u]


def _brand_text(value: Any) -> str:
    for item in _as_list(value):
        if isinstance(item, str) and clean_text(item):
            return clean_text(item)
        if isinstance(item, dict) and clean_text(item.get("name")):
            return clean_text(item.get("name"))
    return ""


def _abs_url(base_url: str, candidate: Any) -> str:
    text = clean_text(candidate)
    if not text or text.startswith("data:"):
        return ""
    try:
        return urljoin(base_url, text)
    except Exception:
        return text


def _scalar_text(value: Any) -> str:
    if isinstance(value, dict):
        return clean_text(value.get("name") or value.get("value"))
    if isinstance(value, list):
        parts = [_scalar_text(v) for v in value[:4]]
        return ", ".join(dedupe_strings(parts))
    if value is None or isinstance(value, bool):
        return ""
    return clean_text(value)


def _extract_variant_options(node: dict[str, Any]) -> dict[str, str]:
    options: dict[str, str] = {}
    for key, label in OPTION_FIELDS:
        value = _scalar_text(node.get(key))
        if value:
            options[label] = value
    for prop in _as_list(node.get("additionalProperty")):
        if not isinstance(prop, dict):
            continue
        name = clean_text(prop.get("name"))
        value = _scalar_text(prop.get("value"))
        if name and value and name.casefold() not in {k.casefold() for k in options}:
            options[name] = value
    return options


def _parse_categories(value: Any) -> list[str]:
    result: list[str] = []
    for item in _as_list(value):
        if isinstance(item, dict):
            item = item.get("name")
        text = clean_text(item)
        if not text:
            continue
        parts = [p.strip() for p in text.split(">")] if ">" in text else [text]
        result.extend(p for p in parts if p)
    return dedupe_strings(result)


def _parse_keywords(value: Any) -> list[str]:
    result: list[str] = []
    for item in _as_list(value):
        if isinstance(item, str):
            result.extend(part.strip() for part in item.split(","))
        elif isinstance(item, dict):
            result.append(clean_text(item.get("name")))
    return dedupe_strings(result)


def _jsonld_fields(node: dict[str, Any], base_url: str) -> dict[str, Any]:
    offers = _extract_offers(node)
    rating_node = node.get("aggregateRating") if isinstance(node.get("aggregateRating"), dict) else {}
    rating = to_float(rating_node.get("ratingValue")) if rating_node else None
    if rating is not None:
        rating = round(rating, 2)
    review_count = to_int(rating_node.get("reviewCount") or rating_node.get("ratingCount")) if rating_node else None
    images = [_abs_url(base_url, u) for u in _ld_image_urls(node.get("image"))]
    images = [u for u in images if u]
    availability_raw = offers.get("availability")
    in_stock, stock_status = availability_to_bool(availability_raw)

    data: dict[str, Any] = {
        "name": clean_text(node.get("name")),
        "description": clean_text(node.get("description")),
        "sku": clean_text(node.get("sku")),
        "gtin": clean_text(node.get("gtin13") or node.get("gtin12") or node.get("gtin14") or node.get("gtin8") or node.get("gtin")),
        "mpn": clean_text(node.get("mpn")),
        "product_id": clean_text(node.get("productID") or node.get("productId")),
        "brand": _brand_text(node.get("brand")),
        "categories": _parse_categories(node.get("category")),
        "keywords": _parse_keywords(node.get("keywords")),
        "images": images,
        "price": offers.get("price"),
        "price_max": offers.get("price_max"),
        "currency": clean_text(offers.get("currency")),
        "availability_raw": availability_raw,
        "in_stock": in_stock,
        "stock_status": stock_status,
        "rating": rating,
        "review_count": review_count,
        "valid_until": offers.get("valid_until"),
        "offers_count": offers.get("offers_count"),
        "variants": [],
        "attributes": [],
    }

    raw_variants = node.get("hasVariant")
    if not raw_variants and isinstance(node.get("isVariantOf"), dict):
        raw_variants = node["isVariantOf"].get("hasVariant")
    variant_nodes = [v for v in _as_list(raw_variants) if isinstance(v, dict)]
    for index, variant in enumerate(variant_nodes):
        variant_offers = _extract_offers(variant)
        options = _extract_variant_options(variant)
        variant_images = [_abs_url(base_url, u) for u in _ld_image_urls(variant.get("image"))]
        variant_price = variant_offers.get("price")
        variant_max = variant_offers.get("price_max")
        variant_in_stock, variant_status = availability_to_bool(variant_offers.get("availability"))
        variant_currency = clean_text(variant_offers.get("currency"))
        data["variants"].append(
            {
                "id": clean_text(variant.get("sku")) or f"v{index + 1}",
                "title": clean_text(variant.get("name"))
                or " / ".join(options.values())
                or f"Option {index + 1}",
                "sku": clean_text(variant.get("sku")),
                "gtin": clean_text(variant.get("gtin13") or variant.get("gtin12") or variant.get("gtin")),
                "price": variant_price,
                "price_max": variant_max if variant_max is not None else variant_price,
                "regular_price": variant_price,
                "sale_price": None,
                "on_sale": False,
                "in_stock": variant_in_stock,
                "stock_status": variant_status,
                "stock_quantity": None,
                "options": options,
                "weight": None,
                "weight_unit": None,
                "dimensions": None,
                "image": (variant_images[0] if variant_images else None),
                "position": index + 1,
                "_currency": variant_currency,
            }
        )
    # ProductGroup markup often carries images only on its variants.
    for variant in data["variants"]:
        image = variant.get("image")
        if image and image not in images:
            images.append(image)
    data["images"] = images

    extra_attributes: list[dict[str, Any]] = []
    for prop in _as_list(node.get("additionalProperty")):
        if not isinstance(prop, dict):
            continue
        name = clean_text(prop.get("name"))
        value = _scalar_text(prop.get("value"))
        if name and value and not any(a["name"].casefold() == name.casefold() for a in extra_attributes):
            extra_attributes.append({"name": name, "values": [value]})
    for key, label in OPTION_FIELDS:
        value = _scalar_text(node.get(key))
        if value and not any(a["name"].casefold() == label.casefold() for a in extra_attributes):
            extra_attributes.append({"name": label, "values": [value]})
    data["attributes"] = extra_attributes
    return data


# ------------------------------------------------------------- HTML specific bits
def _prop_elements(scope: Tag, name: str) -> list[Tag]:
    found: list[Tag] = []
    for tag in scope.find_all(attrs={"itemprop": True}):
        props = [p.strip().lower() for p in str(tag.get("itemprop", "")).split()]
        if name.lower() in props:
            found.append(tag)
    return found


def _prop_text(scope: Tag, name: str) -> str:
    for tag in _prop_elements(scope, name):
        content = tag.get("content")
        if content is not None and clean_text(content):
            return clean_text(content)
        if tag.name in ("img", "a", "link") and (tag.get("src") or tag.get("href")):
            return clean_text(tag.get("src") or tag.get("href"))
        text = clean_text(tag.get_text(" ", strip=True))
        if text:
            return text
    return ""


def _price_from_scope(scope: Tag) -> str:
    for tag in scope.find_all(attrs={"itemprop": True}):
        props = [p.strip().lower() for p in str(tag.get("itemprop", "")).split()]
        if "price" in props:
            content = tag.get("content")
            if content is not None and clean_text(content):
                return clean_text(content)
            text = clean_text(tag.get_text(" ", strip=True))
            if text:
                return text
    return ""


def extract_microdata(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    product_el: Tag | None = None
    for tag in soup.find_all(attrs={"itemtype": True}):
        if "schema.org/product" in str(tag.get("itemtype", "")).lower():
            product_el = tag
            break
    if product_el is None:
        return {}
    image = _prop_text(product_el, "image")
    offers = _prop_elements(product_el, "offers")
    price = ""
    currency = ""
    availability = ""
    for offer in offers or [product_el]:
        price = price or _prop_text(offer, "price")
        currency = currency or _prop_text(offer, "priceCurrency")
        availability = availability or _prop_text(offer, "availability")
        if not price:
            price = _price_from_scope(offer)
    if not price:
        price = _prop_text(product_el, "price")
    if not currency:
        currency = _prop_text(product_el, "priceCurrency")
    brand_scope = None
    for tag in _prop_elements(product_el, "brand"):
        brand_scope = tag
        break
    brand = ""
    if brand_scope is not None:
        brand = _prop_text(brand_scope, "name") or clean_text(brand_scope.get_text(" ", strip=True))
    return {
        "name": _prop_text(product_el, "name"),
        "description": _prop_text(product_el, "description"),
        "sku": _prop_text(product_el, "sku") or _prop_text(product_el, "mpn"),
        "gtin": _prop_text(product_el, "gtin13") or _prop_text(product_el, "gtin") or _prop_text(product_el, "gtin12"),
        "brand": brand,
        "category": _prop_text(product_el, "category"),
        "image": _abs_url(base_url, image) if image else "",
        "price": _money(price) if price else None,
        "currency": currency.upper(),
        "availability": availability,
        "rating": to_float(_prop_text(product_el, "ratingValue")),
        "review_count": to_int(_prop_text(product_el, "reviewCount") or _prop_text(product_el, "ratingCount")),
    }


def extract_opengraph(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    def meta(prop: str) -> str:
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return clean_text(tag.get("content")) if tag and tag.get("content") else ""

    images = []
    for tag in soup.find_all("meta", attrs={"property": "og:image"}):
        url = _abs_url(base_url, tag.get("content"))
        if url:
            images.append(url)
    for tag in soup.find_all("meta", attrs={"property": "og:image:secure_url"}):
        url = _abs_url(base_url, tag.get("content"))
        if url:
            images.append(url)
    price_amount = meta("product:price:amount") or meta("og:price:amount")
    avail_raw = meta("product:availability") or meta("og:availability")
    canonical = soup.find("link", rel=lambda value: value and "canonical" in [v.lower() for v in _as_list(value)])
    canonical_url = _abs_url(base_url, canonical.get("href")) if canonical and canonical.get("href") else ""
    return {
        "title": meta("og:title"),
        "description": meta("og:description"),
        "site_name": meta("og:site_name"),
        "images": dedupe_strings(images),
        "price": _money(price_amount) if price_amount else None,
        "currency": (meta("product:price:currency") or meta("og:price:currency")).upper(),
        "availability": avail_raw,
        "brand": meta("product:brand"),
        "retailer_item_id": meta("product:retailer_item_id"),
        "url": _abs_url(base_url, meta("og:url")) or canonical_url,
        "canonical": canonical_url,
    }


def extract_woo_fields(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    body = soup.body
    body_classes = " ".join(body.get("class") or []) if body else ""
    postid_match = re.search(r"\bpostid-(\d+)\b", body_classes)
    product_id = postid_match.group(1) if postid_match else ""

    if not product_id:
        for selector in (
            'input[name="product_id"]',
            'button[name="add-to-cart"]',
            'input[name="add-to-cart"]',
            "[data-product_id]",
        ):
            tag = soup.select_one(selector)
            if tag is not None:
                value = tag.get("value") if tag.name in ("input", "button") else tag.get("data-product_id")
                if value is None and tag.name == "button":
                    value = tag.get("data-product_id")
                value_text = clean_text(value)
                if value_text.isdigit():
                    product_id = value_text
                    break

    title_tag = soup.select_one("h1.product_title") or soup.select_one(".product_title") or soup.select_one("h1")
    title = clean_text(title_tag.get_text(" ", strip=True)) if title_tag else ""

    price_el = soup.select_one(".summary .price") or soup.select_one("p.price") or soup.select_one(".price")
    current_price = None
    regular_price = None
    price_text = ""
    if price_el is not None:
        ins = price_el.find("ins")
        del_tag = price_el.find("del")
        current_text = clean_text((ins or price_el).get_text(" ", strip=True))
        price_text = clean_text(price_el.get_text(" ", strip=True))
        current_price = parse_price_text(current_text) if current_text else None
        if del_tag is not None:
            regular_price = parse_price_text(del_tag.get_text(" ", strip=True))

    sku_tag = soup.select_one(".sku")
    sku = clean_text(sku_tag.get_text(" ", strip=True)) if sku_tag else ""

    categories = dedupe_strings(
        a.get_text(" ", strip=True) for a in soup.select(".posted_in a")
    )
    tags = dedupe_strings(a.get_text(" ", strip=True) for a in soup.select(".tagged_as a"))

    images: list[str] = []
    for anchor in soup.select("a.woocommerce-product-gallery__image"):
        href = anchor.get("href")
        if href:
            images.append(_abs_url(base_url, href))
    for img in soup.select(
        ".woocommerce-product-gallery__image img, .woocommerce-product-gallery img, .flex-viewport .woocommerce-product-gallery__image img"
    ):
        for attr in ("data-large_image", "data-src", "data-lazy-src", "src"):
            value = img.get(attr)
            if value and not str(value).startswith("data:"):
                images.append(_abs_url(base_url, value))
                break
    images = dedupe_strings(images)

    short_el = soup.select_one(".woocommerce-product-details__short-description")
    short_html = short_el.decode_contents().strip() if short_el is not None else ""
    desc_el = (
        soup.select_one("#tab-description")
        or soup.select_one(".woocommerce-Tabs-panel--description")
        or soup.select_one(".woocommerce-product-details__description")
    )
    desc_html = desc_el.decode_contents().strip() if desc_el is not None else ""
    # Many WooCommerce themes render the tab label inside the panel; drop it when
    # it is only the generic "Description" heading so the text starts with content.
    desc_html = re.sub(r"^\s*<h[1-4][^>]*>\s*Description\s*</h[1-4]>\s*", "", desc_html, flags=re.IGNORECASE)

    attributes: list[dict[str, Any]] = []
    seen_attrs: set[str] = set()
    for row in soup.select(".woocommerce-product-attributes-item, .shop_attributes tr"):
        th = row.find("th")
        td = row.find("td")
        if th is None or td is None:
            continue
        name = clean_text(th.get_text(" ", strip=True))
        value_text = clean_text(td.get_text(" ", strip=True))
        if not name or not value_text or name.casefold() in seen_attrs:
            continue
        seen_attrs.add(name.casefold())
        values = [v.strip() for v in value_text.split(",") if v.strip()] if "," in value_text else [value_text]
        attributes.append({"name": name, "values": values})

    stock_el = soup.select_one(".summary .stock, .stock")
    in_stock: bool | None = None
    if stock_el is not None:
        classes = " ".join(stock_el.get("class") or []).lower()
        stock_text = clean_text(stock_el.get_text(" ", strip=True)).lower()
        if "out-of-stock" in classes or "out of stock" in stock_text or "sold out" in stock_text:
            in_stock = False
        elif "in-stock" in classes or "in stock" in stock_text or "available" in stock_text:
            in_stock = True

    return {
        "product_id": product_id,
        "title": title,
        "price": current_price,
        "regular_price": regular_price,
        "price_text": price_text,
        "sku": sku,
        "categories": categories,
        "tags": tags,
        "images": images,
        "short_description_html": short_html,
        "description_html": desc_html,
        "attributes": attributes,
        "in_stock": in_stock,
    }


# ------------------------------------------------------------------- assembling
def _clean_public_id(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    if text.startswith("gid://shopify/Product/"):
        text = text.rsplit("/", 1)[-1]
    text = re.sub(r"[^A-Za-z0-9._:-]+", "-", text).strip("-")
    return text[:120]


def _handle_from_url(url: str) -> str:
    try:
        path = unquote(urlsplit(url).path or "")
    except Exception:
        return ""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return ""
    last = parts[-1]
    if last.endswith(".html"):
        last = last[:-5]
    return slugify(last) or last


def _derive_options(variants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    accumulated: dict[str, list[str]] = {}
    for variant in variants:
        for name, value in (variant.get("options") or {}).items():
            values = accumulated.setdefault(name, [])
            if value and value not in values:
                values.append(value)
    return [{"name": name, "values": values} for name, values in accumulated.items() if values]


def parse_html_product(
    html_text: str,
    url: str,
    platform: str = "generic",
    default_currency: str = "",
) -> dict[str, Any] | None:
    """Parse one product page. Returns None when the page has no usable product data."""
    if not html_text:
        return None
    try:
        soup = BeautifulSoup(html_text, "lxml")
    except Exception:
        return None

    jsonld_nodes = extract_jsonld_products(soup)
    ld_node = jsonld_nodes[0] if jsonld_nodes else {}
    ld = _jsonld_fields(ld_node, url) if ld_node else {}

    og = extract_opengraph(soup, url)
    micro = extract_microdata(soup, url) if not ld_node else {}
    woo = extract_woo_fields(soup, url) if platform == "woocommerce" else {}
    woo["parsed_variations"] = parse_variation_form(html_text) if platform == "woocommerce" else []
    is_woo = bool(woo)
    if platform == "woocommerce" and not ld_node:
        # Shop/category archives on WooCommerce share the theme's markup and <h1>,
        # so require at least one single-product signal before treating the page
        # as a product.
        body_el = soup.body
        body_classes = {str(c).lower() for c in (body_el.get("class") or [])} if body_el is not None else set()
        single_markup = (
            "single-product" in body_classes
            or soup.select_one(
                ".product_title, .summary .price, .summary .cart, form.cart[data-product_id], "
                ".woocommerce-product-gallery__wrapper, div.product > .summary"
            )
            is not None
        )
        if not single_markup:
            return None

    mode = platform if platform in ("woocommerce", "shopify") else "generic"
    canonical = og.get("canonical") or og.get("url") or url
    if not canonical.startswith(("http://", "https://")):
        canonical = url
    product_url = canonical or url

    # ---- basic identity
    # WooCommerce's JSON-LD name often carries a " – Site Name" suffix, so the
    # product page's own <h1> is the cleaner source when it exists.
    title = (
        (clean_text(woo.get("title")) if is_woo and clean_text(woo.get("title")) else "")
        or clean_text(ld.get("name"))
        or clean_text(woo.get("title"))
        or clean_text(micro.get("name"))
        or clean_text(og.get("title"))
    )
    if not title:
        h1 = soup.find("h1")
        title = clean_text(h1.get_text(" ", strip=True)) if h1 else ""
    if not title:
        return None

    handle = _handle_from_url(product_url) or slugify(title)
    sku = (
        clean_text(ld.get("sku"))
        or clean_text(woo.get("sku"))
        or clean_text(micro.get("sku"))
        or clean_text(og.get("retailer_item_id"))
    )
    gtin = clean_text(ld.get("gtin")) or clean_text(micro.get("gtin"))

    # ---- pricing / stock
    price = ld.get("price")
    regular_price = None
    if price is None and woo.get("price") is not None:
        price = woo.get("price")
    if price is None and micro.get("price") is not None:
        price = micro.get("price")
    if price is None and og.get("price") is not None:
        price = og.get("price")
    if price is None and woo.get("price_text"):
        price = parse_price_text(woo.get("price_text"))
    price = money_round(price) if price is not None else None

    if woo.get("regular_price") is not None and price is not None and woo["regular_price"] > price:
        regular_price = money_round(woo["regular_price"])
    if price is not None and regular_price is None:
        regular_price = price
    if price is not None and regular_price is not None and regular_price < price:
        regular_price = price
    on_sale = bool(price is not None and regular_price is not None and regular_price > price)
    sale_price = price if on_sale else None
    price_max = ld.get("price_max") if ld.get("price_max") is not None else price

    currency = (
        clean_text(ld.get("currency"))
        or clean_text(og.get("currency"))
        or clean_text(micro.get("currency"))
        or clean_text(default_currency)
    ).upper()

    availability_raw = ld.get("availability_raw") or micro.get("availability") or og.get("availability")
    in_stock, stock_status = availability_to_bool(availability_raw)
    if in_stock is None and woo.get("in_stock") is not None:
        in_stock = bool(woo["in_stock"])
        stock_status = "in_stock" if in_stock else "out_of_stock"
    if in_stock is None and ld.get("stock_status") in ("in_stock", "out_of_stock", "on_backorder"):
        in_stock = ld["stock_status"] != "out_of_stock"
        stock_status = ld["stock_status"]
    if in_stock is not None and stock_status == "unknown":
        stock_status = "in_stock" if in_stock else "out_of_stock"

    # ---- merchandising fields
    categories = dedupe_strings(woo.get("categories") or []) if is_woo and woo.get("categories") else list(ld.get("categories") or [])
    if not categories:
        categories = _parse_categories(micro.get("category"))
    tags = dedupe_strings(woo.get("tags") or []) if is_woo and woo.get("tags") else list(ld.get("keywords") or [])
    brand = clean_text(ld.get("brand")) or clean_text(micro.get("brand")) or clean_text(og.get("brand"))
    attributes: list[dict[str, Any]] = []
    for attr in (woo.get("attributes") or []) if is_woo else []:
        if isinstance(attr, dict) and attr.get("name") and attr.get("values"):
            attributes.append({"name": attr["name"], "values": list(attr["values"])})
    if not brand:
        for attr in attributes:
            if attr["name"].casefold() in ("brand", "brands", "manufacturer"):
                brand = attr["values"][0] if attr["values"] else ""
                break
    for attr in ld.get("attributes") or []:
        if not any(a["name"].casefold() == attr["name"].casefold() for a in attributes):
            attributes.append(attr)
    if not ld.get("attributes"):
        # Generic pages without JSON-LD: capture simple product attributes from microdata-ish fields.
        for key, label in OPTION_FIELDS:
            value = clean_text(ld_node.get(key))
            if value and not any(a["name"].casefold() == label.casefold() for a in attributes):
                attributes.append({"name": label, "values": [value]})

    # ---- images
    image_candidates: list[str] = []
    if is_woo:
        image_candidates.extend(woo.get("images") or [])
    image_candidates.extend(ld.get("images") or [])
    image_candidates.extend(og.get("images") or [])
    if micro.get("image"):
        image_candidates.append(micro["image"])
    image_urls = dedupe_strings(u for u in image_candidates if u and not u.startswith("data:"))

    # ---- product id
    raw_public_id = _clean_public_id(ld.get("product_id"))
    url_suffix = short_hash(product_url, 6)
    if mode == "woocommerce":
        woo_id = clean_text(woo.get("product_id"))
        product_id = woo_id if woo_id.isdigit() else (raw_public_id or _clean_public_id(sku) or f"{handle or 'product'}-{url_suffix}")
    elif mode == "shopify":
        product_id = raw_public_id or handle or f"product-{url_suffix}"
    else:
        product_id = raw_public_id or f"{handle or 'product'}-{url_suffix}"

    # ---- images normalised
    images = [
        {
            "id": f"{product_id}-img{index + 1}",
            "src": src,
            "alt": title,
            "position": index + 1,
            "width": None,
            "height": None,
            "variant_ids": [],
        }
        for index, src in enumerate(image_urls)
    ]
    featured_image = images[0]["src"] if images else None

    # ---- descriptions
    description_html = ""
    short_description_html = ""
    if is_woo:
        short_description_html = str(woo.get("short_description_html") or "").strip()
        description_html = str(woo.get("description_html") or "").strip()
    if not description_html and ld.get("description") and "<" in str(ld.get("description")) and ">" in str(ld.get("description")):
        description_html = str(ld["description"])
    raw_description_text = ld.get("description") or micro.get("description") or og.get("description") or ""
    description = html_to_text(description_html) if description_html else html_to_text(raw_description_text)
    short_description = html_to_text(short_description_html) if short_description_html else ""
    if not description and short_description:
        description = short_description

    # ---- variants
    variants: list[dict[str, Any]] = []
    if ld.get("variants"):
        for index, variant in enumerate(ld["variants"]):
            variant_price = money_round(variant.get("price")) if variant.get("price") is not None else None
            variant_max = variant.get("price_max")
            variant_regular = variant_price
            variants.append(
                {
                    "id": str(variant.get("id") or f"{product_id}-v{index + 1}"),
                    "title": clean_text(variant.get("title")) or f"Option {index + 1}",
                    "sku": clean_text(variant.get("sku")),
                    "gtin": clean_text(variant.get("gtin")),
                    "price": variant_price,
                    "price_max": money_round(variant_max) if variant_max is not None else variant_price,
                    "regular_price": variant_regular,
                    "sale_price": None,
                    "on_sale": False,
                    "in_stock": variant.get("in_stock"),
                    "stock_status": variant.get("stock_status") or "unknown",
                    "stock_quantity": None,
                    "options": variant.get("options") or {},
                    "weight": None,
                    "weight_unit": None,
                    "dimensions": None,
                    "image": variant.get("image") or featured_image,
                    "position": index + 1,
                }
            )
            if not currency and variant.get("_currency"):
                currency = clean_text(variant.get("_currency")).upper()
    elif is_woo:
        raw_attrs = [
            {
                "name": attr["name"],
                "terms": [{"name": value, "slug": slugify(value)} for value in attr.get("values", [])],
                "taxonomy": "",
                "has_variations": False,
            }
            for attr in (woo.get("attributes") or [])
            if isinstance(attr, dict) and attr.get("name")
        ]
        _, attr_lookup = _normalize_attributes(raw_attrs)
        price_info = {
            "price": price,
            "regular_price": regular_price,
            "sale_price": sale_price,
            "on_sale": on_sale,
            "currency": currency,
        }
        raw_like = {
            "id": product_id,
            "name": title,
            "sku": sku,
            "global_unique_id": gtin,
            "is_in_stock": in_stock,
            "stock_quantity": None,
            "weight": None,
            "dimensions": None,
            "variations": [],
            "attributes": raw_attrs,
        }
        variants = build_woo_variants(
            raw_like,
            woo.get("parsed_variations") or [],
            attr_lookup,
            price_info,
            title,
            product_id,
            featured_image,
        )
        # A single synthetic default variant is rebuilt below as well; keep it consistent.
        if len(variants) == 1 and variants[0]["id"] == f"{product_id}-default":
            variants[0]["price"] = price
            variants[0]["regular_price"] = regular_price
            variants[0]["sale_price"] = sale_price
            variants[0]["on_sale"] = on_sale
            variants[0]["in_stock"] = in_stock
            variants[0]["stock_status"] = stock_status
            variants[0]["image"] = featured_image

    real_variants = variants if len(variants) > 1 or (variants and variants[0]["id"] != f"{product_id}-default") else []

    if real_variants:
        priced = [v for v in real_variants if isinstance(v.get("price"), (int, float))]
        if priced:
            cheapest = min(priced, key=lambda v: v["price"])
            price = cheapest["price"]
            regular_price = cheapest["regular_price"] if cheapest.get("regular_price") is not None else price
            sale_price = cheapest.get("sale_price")
            on_sale = bool(cheapest.get("on_sale"))
            price_max = max(v["price"] for v in priced)
        # aggregate stock across real variants when availability is known
        stock_values = [v.get("in_stock") for v in real_variants if v.get("in_stock") is not None]
        if stock_values:
            in_stock = any(stock_values)
            stock_status = "in_stock" if in_stock else "out_of_stock"
        variants = real_variants
    else:
        variants = [
            {
                "id": f"{product_id}-default",
                "title": "Default",
                "sku": sku,
                "gtin": gtin,
                "price": price,
                "regular_price": regular_price,
                "sale_price": sale_price,
                "on_sale": on_sale,
                "in_stock": in_stock,
                "stock_status": stock_status,
                "stock_quantity": None,
                "options": {},
                "weight": None,
                "weight_unit": None,
                "dimensions": None,
                "image": featured_image,
                "position": 1,
            }
        ]

    if price is not None:
        if regular_price is None:
            regular_price = price
        if regular_price < price:
            regular_price = price
        on_sale = bool(regular_price > price)
        sale_price = price if on_sale else None
    if price_max is None:
        price_max = price
    if price_max is not None and price is not None and price_max < price:
        price_max = price

    options = _derive_options(variants)
    if not options and ld_node:
        ld_opts = _extract_variant_options(ld_node)
        options = [{"name": name, "values": [value]} for name, value in ld_opts.items()]

    primary_sku = sku or next((v["sku"] for v in variants if v.get("sku")), "")
    primary_gtin = gtin or next((v["gtin"] for v in variants if v.get("gtin")), "")
    rating = ld.get("rating") if ld.get("rating") is not None else micro.get("rating")
    review_count = ld.get("review_count") if ld.get("review_count") is not None else micro.get("review_count")
    vendor = brand
    product_type = categories[0] if categories else ""
    created_at = None
    updated_at = None
    modified_meta = soup.find("meta", attrs={"property": "article:modified_time"})
    if modified_meta and modified_meta.get("content"):
        updated_at = clean_text(modified_meta.get("content"))

    extra: dict[str, Any] = {}
    for key in ("mpn", "valid_until", "offers_count", "availability_raw"):
        value = ld.get(key)
        if value not in (None, "", []):
            extra[key] = value
    if micro.get("category"):
        extra["microdata_category"] = micro["category"]

    return {
        "id": product_id,
        "platform": platform,
        "title": title,
        "handle": handle,
        "product_url": product_url,
        "description_html": description_html,
        "description": description,
        "short_description_html": short_description_html,
        "short_description": short_description,
        "vendor": vendor,
        "brand": brand,
        "product_type": product_type,
        "categories": categories,
        "tags": tags,
        "sku": primary_sku,
        "gtin": primary_gtin,
        "price": price,
        "price_min": price,
        "price_max": price_max,
        "regular_price": regular_price,
        "sale_price": sale_price,
        "currency": currency,
        "on_sale": bool(on_sale),
        "in_stock": in_stock,
        "stock_status": stock_status,
        "stock_quantity": None,
        "total_sales": None,
        "rating": rating,
        "review_count": review_count,
        "featured": False,
        "options": options,
        "variants": variants,
        "attributes": attributes,
        "images": images,
        "featured_image": featured_image,
        "weight": None,
        "weight_unit": None,
        "dimensions": None,
        "created_at": created_at,
        "updated_at": updated_at,
        "published_at": None,
        "scraped_at": utc_now(),
        "extra": extra,
        "source": {"platform": platform, "method": "html"},
    }
