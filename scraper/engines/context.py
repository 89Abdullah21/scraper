"""Per-job execution context: fetcher, progress reporting, product emission and stats."""

from __future__ import annotations

import time
from typing import Any, Callable

from ..common import (
    DEFAULT_USER_AGENT,
    PLATFORM_LABELS,
    JobCancelled,
    utc_now,
)
from ..http import HttpFetcher

_UNSET = object()


class JobContext:
    """Everything an engine needs while a job is running."""

    def __init__(
        self,
        job_id: str,
        options: dict[str, Any],
        detection: dict[str, Any],
        *,
        log_fn: Callable[[str, str], None],
        progress_fn: Callable[[dict[str, Any]], None],
        product_fn: Callable[[dict[str, Any]], bool],
        meta_fn: Callable[..., None],
        cancel_check: Callable[[], bool],
    ) -> None:
        self.job_id = job_id
        self.options = options
        self.detection = detection
        self.store_url: str = detection["store_url"]
        self.store_name: str = detection.get("store_name") or detection["domain"]
        self.platform: str = detection["platform"]
        self.method: str = detection.get("method", "html")
        self.domain: str = detection["domain"]
        self.currency: str = detection.get("currency") or ""
        self.max_products: int = int(options.get("max_products") or 0)
        self.fetch_variations: bool = bool(options.get("fetch_variations", True))
        self.include_out_of_stock: bool = bool(options.get("include_out_of_stock", True))
        self.respect_robots: bool = bool(options.get("respect_robots", True))
        self.delay: float = float(options.get("delay") or 0.0)
        self.user_agent = options.get("user_agent") or DEFAULT_USER_AGENT

        self._log_fn = log_fn
        self._progress_fn = progress_fn
        self._product_fn = product_fn
        self._meta_fn = meta_fn
        self._cancel_check = cancel_check

        self.started_monotonic = time.monotonic()
        self.found = 0
        # Set by an engine when it had to stop paginating before the end of the
        # catalog (e.g. the store API refuses pages past a depth limit).
        self.partial_reason: str | None = None
        self._seen_ids: set[str] = set()
        self._price_sum = 0.0
        self._price_count = 0
        self._price_min: float | None = None
        self._price_max: float | None = None
        self._categories: dict[str, int] = {}
        self._stats_counters = {
            "variants": 0,
            "images": 0,
            "in_stock": 0,
            "out_of_stock": 0,
            "unknown_stock": 0,
            "on_sale": 0,
            "with_variants": 0,
        }

        self._phase = "starting"
        self._message = "Preparing scraper…"
        self._unit = "products"
        self._processed = 0
        self._total: int | None = None

        self.fetcher = HttpFetcher(
            user_agent=self.user_agent,
            delay=self.delay,
            respect_robots=self.respect_robots,
            timeout=25.0,
            max_retries=2,
            log=self.log,
            cancel_check=self.check_cancel,
        )

    # ----------------------------------------------------------------- control
    def check_cancel(self) -> None:
        if self._cancel_check():
            raise JobCancelled()

    def close(self) -> None:
        self.fetcher.close()

    # ---------------------------------------------------------------- reporting
    def log(self, level: str, message: str) -> None:
        self._log_fn(level, message)

    def info(self, message: str) -> None:
        self._log_fn("info", message)

    def warn(self, message: str) -> None:
        self._log_fn("warn", message)

    def error(self, message: str) -> None:
        self._log_fn("error", message)

    def _percent(self, processed: int, total: int | None) -> float | None:
        if total is None or total <= 0:
            return None
        return round(max(0.0, min(99.0, (processed / total) * 100.0)), 1)

    def progress(
        self,
        processed: int | None = None,
        total: Any = _UNSET,
        *,
        message: str | None = None,
        phase: str | None = None,
        unit: str | None = None,
    ) -> None:
        if processed is not None:
            self._processed = max(0, int(processed))
        if total is not _UNSET:
            self._total = None if total is None else max(0, int(total))
        if message is not None:
            self._message = message
        if phase is not None:
            self._phase = phase
        if unit is not None:
            self._unit = unit
        payload = {
            "phase": self._phase,
            "message": self._message,
            "processed": self._processed,
            "total": self._total,
            "found": self.found,
            "unit": self._unit,
            "percent": self._percent(self._processed, self._total),
        }
        self._progress_fn(payload)

    @property
    def current_total(self) -> int | None:
        return self._total

    # -------------------------------------------------------------------- meta
    def update_meta(self, **fields: Any) -> None:
        self._meta_fn(**fields)

    def set_currency(self, code: str | None) -> None:
        code = (code or "").strip().upper()
        if code and code != self.currency:
            self.currency = code
            self.update_meta(currency=code)

    # ------------------------------------------------------------------ output
    def emit(self, product: dict[str, Any]) -> bool:
        """Persist one normalised product. Returns True when it was stored."""
        if not product:
            return False
        if product.get("in_stock") is False and not self.include_out_of_stock:
            return False
        product_id = str(product.get("id") or "").strip()
        if not product_id:
            return False
        if product_id in self._seen_ids:
            return False
        self._seen_ids.add(product_id)
        product["id"] = product_id
        product.setdefault("scraped_at", utc_now())

        currency = (product.get("currency") or "").strip().upper()
        if currency:
            product["currency"] = currency
            self.set_currency(currency)

        stored = self._product_fn(product)
        if not stored:
            return False
        self.found += 1
        self._accumulate(product)
        return True

    def _accumulate(self, product: dict[str, Any]) -> None:
        variants = product.get("variants") or []
        images = product.get("images") or []
        c = self._stats_counters
        c["variants"] += len(variants)
        c["images"] += len(images)
        if len(variants) > 1:
            c["with_variants"] += 1
        if product.get("in_stock") is True:
            c["in_stock"] += 1
        elif product.get("in_stock") is False:
            c["out_of_stock"] += 1
        else:
            c["unknown_stock"] += 1
        if product.get("on_sale"):
            c["on_sale"] += 1
        price = product.get("price")
        if isinstance(price, (int, float)) and not isinstance(price, bool):
            self._price_sum += float(price)
            self._price_count += 1
            if self._price_min is None or price < self._price_min:
                self._price_min = float(price)
            if self._price_max is None or price > self._price_max:
                self._price_max = float(price)
        for category in product.get("categories") or []:
            if category:
                self._categories[category] = self._categories.get(category, 0) + 1

    def build_stats(self) -> dict[str, Any]:
        c = self._stats_counters
        top_categories = sorted(self._categories.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:60]
        stats = {
            "products": self.found,
            "variants": c["variants"],
            "images": c["images"],
            "in_stock": c["in_stock"],
            "out_of_stock": c["out_of_stock"],
            "unknown_stock": c["unknown_stock"],
            "on_sale": c["on_sale"],
            "with_variants": c["with_variants"],
            "avg_price": round(self._price_sum / self._price_count, 2) if self._price_count else None,
            "min_price": round(self._price_min, 2) if self._price_min is not None else None,
            "max_price": round(self._price_max, 2) if self._price_max is not None else None,
            "currency": self.currency,
            "store_name": self.store_name,
            "domain": self.domain,
            "platform": self.platform,
            "platform_label": PLATFORM_LABELS.get(self.platform, self.platform),
            "method": self.method,
            "categories": [{"name": name, "count": count} for name, count in top_categories],
            "duration_seconds": round(time.monotonic() - self.started_monotonic, 2),
        }
        if self.partial_reason:
            stats["partial_reason"] = self.partial_reason
        return stats
