"""Shared helpers used across the scraper engines."""

from __future__ import annotations

import hashlib
import html as html_lib
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PLATFORM_LABELS = {
    "shopify": "Shopify",
    "woocommerce": "WooCommerce",
    "generic": "Generic HTML",
}

METHOD_LABELS = {
    "products_json": "Shopify Products JSON",
    "store_api": "WooCommerce Store API",
    "html": "HTML / JSON-LD crawl",
}

STATUS_LABELS = {
    "queued": "Queued",
    "running": "Running",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}


class ScrapeError(Exception):
    """A user-facing scraping error."""

    code = "scrape_error"
    # HTTP status for errors raised from a non-success response (when known).
    status_code: int | None = None
    detail: str = ""


class RobotsDisallowed(ScrapeError):
    code = "robots_disallowed"


class BlockedError(ScrapeError):
    code = "blocked"


class RateLimitedError(ScrapeError):
    code = "rate_limited"


class NotFoundError(ScrapeError):
    code = "not_found"


class JobCancelled(Exception):
    """Raised internally when a user cancels a running job."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_seconds(iso_value: str | None) -> float | None:
    if not iso_value:
        return None
    try:
        return datetime.fromisoformat(iso_value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def normalize_url(raw: Any) -> str:
    """Validate and normalise a user supplied http(s) URL."""
    if not isinstance(raw, str):
        raise ValueError("Enter a store URL.")
    value = raw.strip()
    if not value:
        raise ValueError("Enter a store URL.")
    if len(value) > 2048:
        raise ValueError("That URL is too long.")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value):
        value = "https://" + value.lstrip("/")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ValueError("That doesn't look like a valid URL.") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs are supported.")
    try:
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError("That URL has an invalid host or port.") from exc
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("That doesn't look like a valid store URL.")
    if "." not in host and host not in ("localhost",):
        raise ValueError("That doesn't look like a valid store URL (missing a domain).")
    netloc = f"[{host.lower()}]" if ":" in host else host.lower()
    if port:
        netloc = f"{netloc}:{port}"
    path = parts.path or ""
    if path == "/":
        path = ""
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def store_origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def domain_from_url(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def path_and_query(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path or "/"
    return f"{path}?{parts.query}" if parts.query else path


def clean_text(value: Any) -> str:
    """Collapse whitespace and decode HTML entities once."""
    if value is None:
        return ""
    text = html_lib.unescape(str(value))
    return re.sub(r"\s+", " ", text).strip()


def html_to_text(value: Any) -> str:
    """Convert an HTML fragment to readable plain text, preserving structure."""
    if value is None:
        return ""
    raw = str(value)
    if not raw.strip():
        return ""
    if "<" not in raw and ">" not in raw and "&" not in raw:
        return re.sub(r"\s+", " ", raw).strip()
    try:
        soup = BeautifulSoup(raw, "lxml")
    except Exception:  # pragma: no cover - extremely malformed input
        return clean_text(raw)
    for tag in soup(["script", "style", "noscript", "template", "svg", "iframe"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(
        ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "blockquote", "table", "ul", "ol", "pre"]
    ):
        tag.append("\n")
    for tag in soup.find_all(["td", "th"]):
        tag.append(" ")
    # Join text nodes directly so inline markup never introduces stray spaces
    # before punctuation ("<strong>stoneware</strong>." stays "stoneware.").
    # Block-level separation comes from the newlines appended above.
    text = soup.get_text("")
    text = text.replace("\xa0", " ").replace("\u200b", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def slugify(value: Any) -> str:
    text = clean_text(value).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def short_hash(value: str, length: int = 7) -> str:
    return hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()[:length]


def dedupe(items: Iterable[Any]) -> list[Any]:
    seen: set[Any] = set()
    result: list[Any] = []
    for item in items:
        if item is None:
            continue
        try:
            if item in seen:
                continue
            seen.add(item)
        except TypeError:
            marker = repr(item)
            if marker in seen:
                continue
            seen.add(marker)
        result.append(item)
    return result


def dedupe_strings(items: Iterable[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = clean_text(item)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def to_float(value: Any) -> float | None:
    """Convert a numeric-ish value to float, returning None when not possible."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return float(value)
    text = clean_text(value).replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def to_int(value: Any) -> int | None:
    number = to_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
        return None


def money_round(value: Any, places: int = 2) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    quant = Decimal("1").scaleb(-places)
    return float(dec.quantize(quant, rounding=ROUND_HALF_UP))


def minor_to_major(value: Any, minor_unit: Any) -> float | None:
    """WooCommerce Store API returns prices in minor units (e.g. 3900 -> 39.00)."""
    number = to_float(value)
    if number is None:
        return None
    unit = to_int(minor_unit)
    if unit is None or unit < 0 or unit > 6:
        unit = 2
    try:
        dec = Decimal(str(value)) / (Decimal(10) ** unit)
    except (InvalidOperation, ValueError):
        return None
    return float(dec)


def parse_price_text(value: Any) -> float | None:
    """Best-effort price extraction from display strings like 'RM 39.00' or '1.299,00 €'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return to_float(value)
    text = str(value)
    if "<" in text and ">" in text:
        text = html_to_text(text)
    text = text.replace("\xa0", " ").replace("\u202f", " ").replace("\u2009", " ")
    match = re.search(r"\d(?:[\d\s.,']*\d)?", text)
    if not match:
        return None
    token = re.sub(r"[\s']", "", match.group(0))
    if token.count(",") and token.count("."):
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif token.count(","):
        parts = token.split(",")
        if len(parts) > 2:
            if len(parts[-1]) in (1, 2):
                token = "".join(parts[:-1]).replace(".", "") + "." + parts[-1]
            else:
                token = "".join(parts)
        else:
            left, right = parts
            if len(right) in (1, 2):
                token = left + "." + right
            else:
                token = left + right
    elif token.count(".") > 1:
        parts = token.split(".")
        if len(parts[-1]) in (1, 2):
            token = "".join(parts[:-1]) + "." + parts[-1]
        else:
            token = "".join(parts)
    elif token.count(".") == 1:
        left, right = token.split(".")
        if len(right) == 3 and len(left) <= 3:
            token = left + right
    try:
        return money_round(float(token))
    except ValueError:
        return None


def availability_to_bool(value: Any) -> tuple[bool | None, str]:
    """Map a schema.org availability URL/string to (in_stock, stock_status)."""
    if value is None:
        return None, "unknown"
    if isinstance(value, bool):
        return value, "in_stock" if value else "out_of_stock"
    text = str(value).strip().lower()
    if not text:
        return None, "unknown"
    token = text.rstrip("/").rsplit("/", 1)[-1].split("#")[-1]
    if token in ("instock", "onlineonly", "limitedavailability", "instoreonly", "preorder", "presale"):
        return True, "in_stock"
    if token in ("outofstock", "soldout", "discontinued", "oos"):
        return False, "out_of_stock"
    if token in ("backorder", "onbackorder"):
        return True, "on_backorder"
    if "out" in token and "stock" in token:
        return False, "out_of_stock"
    if "stock" in token:
        return True, "in_stock"
    return None, "unknown"


def safe_filename(value: str, fallback: str = "catalog") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value or "").strip("-._")
    return cleaned[:80] or fallback
