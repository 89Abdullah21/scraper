"""WooCommerce engine — public Store API with automatic HTML variation enrichment."""

from __future__ import annotations

from typing import Any

from ..common import (
    JobCancelled,
    ScrapeError,
    clean_text,
    to_int,
)
from .context import JobContext
from .woo_common import normalize_woo_product, parse_variation_form

PER_PAGE = 100
MAX_PAGES = 500


def scrape_woocommerce_api(ctx: JobContext) -> None:
    endpoint = ctx.store_url + "/wp-json/wc/store/v1/products"
    estimated = ctx.detection.get("estimated_products")
    if ctx.max_products:
        target_total: int | None = (
            min(estimated, ctx.max_products) if isinstance(estimated, int) and estimated > 0 else ctx.max_products
        )
    else:
        target_total = estimated if isinstance(estimated, int) and estimated > 0 else None

    ctx.progress(
        0,
        total=target_total,
        phase="catalog",
        unit="products",
        message="Fetching catalog from the WooCommerce Store API…",
    )

    page = 1
    raw_processed = 0
    variation_failures = 0
    last_variation_error = ""
    while page <= MAX_PAGES:
        ctx.check_cancel()
        if ctx.max_products and ctx.found >= ctx.max_products:
            break

        try:
            response = ctx.fetcher.get(
                endpoint,
                params={
                    "per_page": PER_PAGE,
                    "page": page,
                    "orderby": "id",
                    "order": "asc",
                },
            )
        except JobCancelled:
            raise
        except ScrapeError as exc:
            # Only a first-page failure means the endpoint itself is unusable.
            # Later pages can fail on large catalogs (some stores reject deep
            # pagination with HTTP 400): keep what was collected and finish.
            if page == 1 or ctx.found == 0:
                raise
            status = getattr(exc, "status_code", None)
            detail = getattr(exc, "detail", "") or ""
            reason = f"HTTP {status}" + (f": {detail}" if detail else "") if status else str(exc)
            keep = ctx.found
            if status in (429, 500, 502, 503, 504):
                ctx.partial_reason = (
                    f"The store's API returned {reason} at page {page}; the {keep} products collected "
                    "so far are kept. Run the job again with a larger crawl delay to try for more."
                )
            else:
                ctx.partial_reason = (
                    f"The store's API stopped returning products at page {page} ({reason}); the {keep} "
                    "products collected so far are kept. The store likely limits how deep its API can be paged."
                )
            ctx.warn(ctx.partial_reason)
            break
        total_header = to_int(response.headers.get("x-wp-total"))
        total_pages = to_int(response.headers.get("x-wp-totalpages"))
        if page == 1 and total_header is not None:
            target_total = min(total_header, ctx.max_products) if ctx.max_products else total_header
            if target_total == 0:
                target_total = None
            ctx.progress(processed=0, total=target_total)
        try:
            items: Any = response.json()
        except ValueError as exc:
            raise ScrapeError(
                "The WooCommerce Store API returned a non-JSON response. The endpoint may be protected."
            ) from exc
        if not isinstance(items, list):
            message = ""
            if isinstance(items, dict):
                message = clean_text(items.get("message"))
            raise ScrapeError(
                "The WooCommerce Store API returned an unexpected response"
                + (f": {message}" if message else ".")
            )
        if not items:
            break

        for raw in items:
            ctx.check_cancel()
            raw_processed += 1
            parsed_variations: list[dict[str, Any]] | None = None
            if isinstance(raw, dict) and raw.get("type") == "variable" and ctx.fetch_variations:
                permalink = clean_text(raw.get("permalink"))
                if permalink:
                    ctx.progress(
                        processed=raw_processed - 1,
                        total=target_total,
                        phase="catalog",
                        unit="products",
                        message=f"Enriching variants for “{clean_text(raw.get('name'))[:48]}”…",
                    )
                    try:
                        variant_response = ctx.fetcher.get(permalink)
                        parsed_variations = parse_variation_form(variant_response.text)
                        if not parsed_variations:
                            ctx.log(
                                "debug",
                                f"No embedded variation data found on the page for '{clean_text(raw.get('name'))}'.",
                            )
                    except JobCancelled:
                        raise
                    except ScrapeError as exc:
                        variation_failures += 1
                        last_variation_error = str(exc)
                        ctx.log(
                            "debug",
                            f"Could not load variation details for '{clean_text(raw.get('name'))}': {exc}",
                        )
                    except Exception as exc:  # defensive: never lose the product over enrichment
                        variation_failures += 1
                        last_variation_error = str(exc)
                        ctx.log("debug", f"Variation parsing failed: {exc}")

            product = None
            try:
                product = normalize_woo_product(
                    raw,
                    ctx.store_url,
                    ctx.currency,
                    parsed_variations=parsed_variations,
                    source_method="store_api",
                )
            except Exception as exc:
                ctx.warn(f"Skipped a malformed WooCommerce product record (#{raw_processed}): {exc}")
            if product is not None:
                ctx.emit(product)

            ctx.progress(
                processed=raw_processed,
                total=target_total,
                phase="catalog",
                unit="products",
                message=f"Reading Store API page {page} · {ctx.found} products collected",
            )
            if ctx.max_products and ctx.found >= ctx.max_products:
                break

        if variation_failures:
            ctx.warn(
                f"Variant-level details could not be loaded for {variation_failures} variable product(s) "
                f"({last_variation_error[:140]}). Those products keep their attribute combinations without per-variant prices."
            )
            variation_failures = 0

        if ctx.max_products and ctx.found >= ctx.max_products:
            break
        if total_pages is not None:
            if total_pages <= 0 or page >= total_pages:
                break
        elif len(items) < PER_PAGE:
            break
        page += 1

    if page > MAX_PAGES:
        ctx.warn(f"Stopped after {MAX_PAGES} API pages as a safety limit.")
