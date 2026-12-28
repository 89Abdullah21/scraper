"""Background job manager for running and controlling scrape jobs."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .common import domain_from_url, normalize_url, store_origin, utc_now
from .db import Database
from .runner import run_job

logger = logging.getLogger("cartograph.jobs")

ALLOWED_META_FIELDS = {"store_url", "store_name", "platform", "method", "currency"}


class JobManager:
    def __init__(self, db: Database, max_workers: int = 3, recover_stale: bool = True) -> None:
        self.db = db
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cartograph-job")
        self._lock = threading.RLock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._positions: dict[str, int] = {}
        self._last_progress: dict[str, dict[str, Any]] = {}
        self._last_progress_write: dict[str, float] = {}
        if recover_stale:
            now = utc_now()
            recovered = self.db.mark_interrupted_jobs(now, now)
            if recovered:
                logger.warning("Marked %s interrupted job(s) as failed on startup.", recovered)

    # ---------------------------------------------------------------- creation
    def create_job(
        self,
        url: str,
        options: dict[str, Any],
        *,
        inline: bool = False,
        time_budget: float | None = None,
    ) -> dict[str, Any]:
        """Create a job and run it.

        By default the job is handed to the worker pool and this returns the
        queued record immediately. With ``inline=True`` (serverless hosting such
        as Vercel, where nothing survives the response) the scrape runs inside
        the current thread — bounded by ``time_budget`` seconds, after which it
        stops early and keeps what it collected — and the finished record is
        returned.
        """
        normalized = normalize_url(url)
        job_id = uuid.uuid4().hex[:12]
        now = utc_now()
        base = store_origin(normalized)
        progress = {
            "phase": "queued",
            "message": "Queued — waiting for a free worker…",
            "processed": 0,
            "total": None,
            "found": 0,
            "unit": "products",
            "percent": None,
        }
        job = self.db.create_job(
            job_id,
            normalized,
            base,
            options.get("platform", "auto"),
            options,
            progress,
            now,
        )
        cancel_event = threading.Event()
        with self._lock:
            self._cancel_events[job_id] = cancel_event
            self._positions[job_id] = 0
            self._last_progress[job_id] = dict(progress)
            self._last_progress_write[job_id] = 0.0
        if inline:
            self._execute_job(job_id, normalized, options, cancel_event, time_budget)
            return self.db.get_job(job_id) or job
        self.executor.submit(self._execute_job, job_id, normalized, options, cancel_event, None)
        return job

    def _execute_job(
        self,
        job_id: str,
        url: str,
        options: dict[str, Any],
        cancel_event: threading.Event,
        time_budget: float | None = None,
    ) -> None:
        try:
            run_job(self, job_id, url, options, cancel_event, time_budget=time_budget)
        except Exception as exc:  # final safety net; run_job normally handles everything
            logger.exception("Worker crashed for job %s", job_id)
            try:
                self.log(job_id, "error", f"Unexpected worker error: {exc}")
                self.finish_job(job_id, "failed", stats=None, progress=None, error=f"Unexpected worker error: {exc}")
            except Exception:
                pass
        finally:
            with self._lock:
                self._cancel_events.pop(job_id, None)
                self._positions.pop(job_id, None)
                self._last_progress.pop(job_id, None)
                self._last_progress_write.pop(job_id, None)

    # ------------------------------------------------------------------ updates
    def mark_running(self, job_id: str) -> None:
        now = utc_now()
        self.db.update_job(
            job_id,
            status="running",
            started_at=now,
            updated_at=now,
            error=None,
        )

    def log(self, job_id: str, level: str, message: str) -> None:
        level = level if level in ("info", "warn", "error", "success", "debug") else "info"
        try:
            self.db.add_log(job_id, utc_now(), level, message)
        except Exception:
            logger.exception("Could not persist log line for job %s", job_id)

    def update_meta(self, job_id: str, **fields: Any) -> None:
        filtered = {k: v for k, v in fields.items() if k in ALLOWED_META_FIELDS and v is not None}
        if filtered:
            filtered["updated_at"] = utc_now()
            self.db.update_job(job_id, **filtered)

    def update_progress(self, job_id: str, payload: dict[str, Any]) -> None:
        now_mono = time.monotonic()
        write = False
        with self._lock:
            previous = self._last_progress.get(job_id) or {}
            self._last_progress[job_id] = dict(payload)
            last_write = self._last_progress_write.get(job_id, 0.0)
            phase_changed = previous.get("phase") != payload.get("phase")
            if phase_changed or now_mono - last_write >= 0.3:
                self._last_progress_write[job_id] = now_mono
                write = True
        if write:
            try:
                self.db.update_job(job_id, progress=payload, updated_at=utc_now())
            except Exception:
                logger.exception("Could not persist progress for job %s", job_id)

    def add_product(self, job_id: str, product: dict[str, Any]) -> bool:
        with self._lock:
            position = self._positions.get(job_id, 0) + 1
        stored = self.db.add_product(job_id, position, product)
        if stored:
            with self._lock:
                self._positions[job_id] = position
        return stored

    def finish_job(
        self,
        job_id: str,
        status: str,
        stats: dict[str, Any] | None = None,
        progress: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = utc_now()
        fields: dict[str, Any] = {
            "status": status,
            "finished_at": now,
            "updated_at": now,
            "error": error,
        }
        if stats is not None:
            fields["stats"] = stats
        if progress is not None:
            fields["progress"] = progress
        self.db.update_job(job_id, **fields)

    # ------------------------------------------------------------------ control
    def cancel_job(self, job_id: str) -> bool:
        job = self.db.get_job(job_id)
        if job is None or job["status"] not in ("queued", "running"):
            return False
        self.db.update_job(job_id, cancel_requested=True, updated_at=utc_now())
        with self._lock:
            event = self._cancel_events.get(job_id)
        if event is not None:
            event.set()
        return True

    def restart_job(
        self,
        job_id: str,
        *,
        inline: bool = False,
        time_budget: float | None = None,
    ) -> dict[str, Any] | None:
        job = self.db.get_job(job_id)
        if job is None:
            return None
        settings = dict(job.get("settings") or {})
        options = normalize_options(settings, fallback_url=job["url"])
        return self.create_job(job["url"], options, inline=inline, time_budget=time_budget)

    def shutdown(self, wait: bool = False) -> None:
        self.executor.shutdown(wait=wait, cancel_futures=True)


def parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def normalize_options(data: dict[str, Any] | None, fallback_url: str | None = None) -> dict[str, Any]:
    """Validate and normalise job creation settings. Raises ValueError for bad input."""
    data = data or {}
    url = normalize_url(data.get("url") or fallback_url or "")
    platform = str(data.get("platform") or "auto").strip().lower()
    if platform not in ("auto", "shopify", "woocommerce", "generic"):
        raise ValueError("Platform must be one of: auto, shopify, woocommerce, generic.")

    raw_max = data.get("max_products", 0)
    if raw_max in (None, ""):
        raw_max = 0
    try:
        max_products = int(raw_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("Max products must be a whole number (0 means all).") from exc
    if max_products < 0:
        raise ValueError("Max products cannot be negative. Use 0 for the whole catalog.")
    if max_products > 10000:
        raise ValueError("Max products is capped at 10,000 per job.")

    raw_delay = data.get("delay", 0.4)
    if raw_delay in (None, ""):
        raw_delay = 0.4
    try:
        delay = float(raw_delay)
    except (TypeError, ValueError) as exc:
        raise ValueError("Crawl delay must be a number of seconds.") from exc
    if delay < 0 or delay > 30:
        raise ValueError("Crawl delay must be between 0 and 30 seconds.")

    user_agent = str(data.get("user_agent") or "").strip()
    if len(user_agent) > 300:
        raise ValueError("User agent is too long.")

    options: dict[str, Any] = {
        "url": url,
        "platform": platform,
        "max_products": max_products,
        "delay": round(delay, 2),
        "fetch_variations": parse_bool(data.get("fetch_variations"), True),
        "include_out_of_stock": parse_bool(data.get("include_out_of_stock"), True),
        "respect_robots": parse_bool(data.get("respect_robots"), True),
    }
    if user_agent:
        options["user_agent"] = user_agent
    return options
