"""Job runner: detection → engine selection → execution → final stats."""

from __future__ import annotations

import threading
import time
from typing import Any

from .common import (
    JobCancelled,
    RobotsDisallowed,
    ScrapeError,
    domain_from_url,
)
from .detect import detect_store
from .engines.context import JobContext
from .engines.html_crawler import scrape_html
from .engines.shopify import scrape_shopify
from .engines.woocommerce import scrape_woocommerce_api


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "0s"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def _empty_stats() -> dict[str, Any]:
    return {
        "products": 0,
        "variants": 0,
        "images": 0,
        "in_stock": 0,
        "out_of_stock": 0,
        "unknown_stock": 0,
        "on_sale": 0,
        "with_variants": 0,
        "avg_price": None,
        "min_price": None,
        "max_price": None,
        "currency": "",
        "store_name": "",
        "domain": "",
        "platform": "",
        "platform_label": "",
        "method": "",
        "categories": [],
        "duration_seconds": 0,
    }


def _fail(manager: Any, job_id: str, error: str, stats: dict[str, Any] | None, ctx: JobContext | None, cancel_event: threading.Event) -> None:
    manager.log(job_id, "error", error)
    job = manager.db.get_job(job_id) or {}
    progress = dict(job.get("progress") or {})
    progress.update(
        {
            "phase": "failed",
            "message": error[:220],
            "found": ctx.found if ctx else 0,
            "unit": "products",
        }
    )
    if ctx:
        progress["processed"] = ctx.found
    manager.finish_job(job_id, "failed", stats=stats or _empty_stats(), progress=progress, error=error)


def run_job(
    manager: Any,
    job_id: str,
    url: str,
    options: dict[str, Any],
    cancel_event: threading.Event,
    *,
    time_budget: float | None = None,
) -> None:
    """Execute one scrape job. All exceptions are converted into job state.

    ``time_budget`` (seconds) is used when the job runs inline inside an HTTP
    request on serverless hosting: when the budget runs out the scrape stops
    gracefully, keeps the products collected so far and is marked cancelled.
    """
    db = manager.db
    ctx: JobContext | None = None
    deadline = time.monotonic() + float(time_budget) if time_budget and time_budget > 0 else None

    def should_stop() -> bool:
        if cancel_event.is_set():
            return True
        return deadline is not None and time.monotonic() >= deadline

    try:
        if cancel_event.is_set():
            manager.log(job_id, "warn", "Job cancelled before it started.")
            progress = {"phase": "cancelled", "message": "Cancelled by user.", "processed": 0, "total": None, "found": 0, "unit": "products", "percent": None}
            manager.finish_job(job_id, "cancelled", stats=_empty_stats(), progress=progress, error=None)
            return

        manager.mark_running(job_id)
        manager.log(job_id, "info", f"Starting scrape for {url}")

        detection = detect_store(
            url,
            platform=options.get("platform", "auto"),
            respect_robots=bool(options.get("respect_robots", True)),
            user_agent=options.get("user_agent"),
            log=lambda level, message: manager.log(job_id, level, message),
            timeout=18.0,
        )
        manager.update_meta(
            job_id,
            store_url=detection["store_url"],
            store_name=detection["store_name"],
            platform=detection["platform"],
            method=detection["method"],
            currency=detection.get("currency") or "",
        )
        manager.log(
            job_id,
            "info",
            f"Detected {detection['platform_label']} · store: {detection['store_name']} · currency: {detection.get('currency') or 'unknown'}",
        )
        for note in detection.get("notes") or []:
            manager.log(job_id, "info", note)
        for warning in detection.get("warnings") or []:
            manager.log(job_id, "warn", warning)

        ctx = JobContext(
            job_id,
            options,
            detection,
            log_fn=lambda level, message: manager.log(job_id, level, message),
            progress_fn=lambda payload: manager.update_progress(job_id, payload),
            product_fn=lambda product: manager.add_product(job_id, product),
            meta_fn=lambda **fields: manager.update_meta(job_id, **fields),
            cancel_check=should_stop,
        )

        if detection["platform"] == "shopify" and detection["method"] == "products_json":
            scrape_shopify(ctx)
        elif detection["platform"] == "woocommerce" and detection["method"] == "store_api":
            scrape_woocommerce_api(ctx)
        else:
            scrape_html(ctx)

        ctx.check_cancel()
        stats = ctx.build_stats()
        if ctx.found == 0:
            manager.log(
                job_id,
                "warn",
                "The scrape finished but no products were collected. The catalog may be empty, "
                "hidden behind a filter, or not expose structured product data.",
            )
        manager.log(
            job_id,
            "success",
            f"Scrape complete — {ctx.found} products, {stats['variants']} variants, {stats['images']} images "
            f"in {_format_duration(stats['duration_seconds'])}.",
        )
        final_progress = {
            "phase": "done",
            "message": (
                "Completed — partial catalog"
                if ctx.partial_reason and ctx.found
                else ("Completed" if ctx.found else "Completed — no products found")
            ),
            "processed": ctx.found,
            "total": ctx.found,
            "found": ctx.found,
            "unit": "products",
            "percent": 100.0,
        }
        manager.finish_job(job_id, "completed", stats=stats, progress=final_progress, error=None)

    except JobCancelled:
        stats = ctx.build_stats() if ctx else _empty_stats()
        hit_deadline = deadline is not None and time.monotonic() >= deadline
        if hit_deadline:
            kept = ctx.found if ctx else 0
            manager.log(
                job_id,
                "warn",
                f"Time limit reached ({_format_duration(time_budget)}) — stopped early and kept {kept} product(s). "
                "On serverless hosting a scrape must finish inside one request: raise the function's maxDuration "
                "with CARTOGRAPH_SYNC_BUDGET, lower the crawl delay, or set Max products for large catalogs.",
            )
            cancel_message = f"Time limit reached after {_format_duration(time_budget)} — partial results kept"
        else:
            manager.log(job_id, "warn", "Scrape cancelled by user.")
            cancel_message = "Cancelled by user."
        job = db.get_job(job_id) or {}
        progress = dict(job.get("progress") or {})
        progress.update(
            {
                "phase": "cancelled",
                "message": cancel_message,
                "processed": ctx.found if ctx else 0,
                "found": ctx.found if ctx else 0,
                "unit": "products",
            }
        )
        if ctx and ctx.found and stats:
            stats["duration_seconds"] = round(max(0.0, stats.get("duration_seconds") or 0), 2)
        manager.finish_job(job_id, "cancelled", stats=stats, progress=progress, error=None)

    except RobotsDisallowed as exc:
        _fail(manager, job_id, str(exc), ctx.build_stats() if ctx else None, ctx, cancel_event)

    except ScrapeError as exc:
        _fail(manager, job_id, str(exc), ctx.build_stats() if ctx else None, ctx, cancel_event)

    except Exception as exc:  # pragma: no cover - defensive final guard
        import traceback

        traceback.print_exc()
        _fail(
            manager,
            job_id,
            f"Unexpected error while scraping {domain_from_url(url)}: {exc}",
            ctx.build_stats() if ctx else None,
            ctx,
            cancel_event,
        )

    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
