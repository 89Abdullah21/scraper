"""SQLite persistence for jobs, logs and scraped products."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    store_url TEXT,
    store_name TEXT,
    platform TEXT,
    requested_platform TEXT,
    method TEXT,
    currency TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    progress_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    settings_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);

CREATE TABLE IF NOT EXISTS products (
    job_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    title TEXT,
    vendor TEXT,
    sku TEXT,
    category TEXT,
    price REAL,
    regular_price REAL,
    currency TEXT,
    in_stock INTEGER,
    on_sale INTEGER,
    variants_count INTEGER,
    image TEXT,
    product_url TEXT,
    data_json TEXT NOT NULL,
    PRIMARY KEY (job_id, product_id),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_products_job_pos ON products(job_id, position);
CREATE INDEX IF NOT EXISTS idx_products_job_price ON products(job_id, price);

CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_logs_job ON job_logs(job_id, id);
"""

JOB_JSON_FIELDS = ("progress", "stats", "settings")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------- jobs
    @staticmethod
    def _decode_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        job = dict(row)
        for field in JOB_JSON_FIELDS:
            key = field + "_json"
            raw = job.pop(key, None)
            try:
                job[field] = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                job[field] = {}
        job["cancel_requested"] = bool(job.get("cancel_requested"))
        return job

    def create_job(
        self,
        job_id: str,
        url: str,
        store_url: str,
        requested_platform: str,
        settings: dict[str, Any],
        progress: dict[str, Any],
        created_at: str,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO jobs (id, url, store_url, requested_platform, status, progress_json, settings_json, created_at, updated_at, currency)
                    VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, '')
                    """,
                    (
                        job_id,
                        url,
                        store_url,
                        requested_platform,
                        json.dumps(progress, ensure_ascii=False),
                        json.dumps(settings, ensure_ascii=False),
                        created_at,
                        created_at,
                    ),
                )
        finally:
            conn.close()
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._decode_job(row)
        finally:
            conn.close()

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            return [self._decode_job(row) for row in rows if row is not None]  # type: ignore[misc]
        finally:
            conn.close()

    def update_job(self, job_id: str, **fields: Any) -> None:
        allowed = {
            "store_url",
            "store_name",
            "platform",
            "method",
            "currency",
            "status",
            "progress_json",
            "progress",
            "stats_json",
            "stats",
            "error",
            "cancel_requested",
            "started_at",
            "finished_at",
            "updated_at",
        }
        sets: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("progress", "stats"):
                key = key + "_json"
                value = json.dumps(value or {}, ensure_ascii=False)
            if key == "cancel_requested":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return
        values.append(job_id)
        conn = self._connect()
        try:
            with conn:
                conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", values)
        finally:
            conn.close()

    def delete_job(self, job_id: str) -> bool:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                return cursor.rowcount > 0
        finally:
            conn.close()

    def mark_interrupted_jobs(self, finished_at: str, now_iso: str) -> int:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, progress_json FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
            with conn:
                for row in rows:
                    try:
                        progress = json.loads(row["progress_json"] or "{}")
                    except ValueError:
                        progress = {}
                    progress["phase"] = "failed"
                    progress["message"] = "Interrupted when the server stopped."
                    conn.execute(
                        """
                        UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, updated_at = ?, progress_json = ?
                        WHERE id = ?
                        """,
                        (
                            "The server stopped before this job finished. Run it again to complete the scrape.",
                            finished_at,
                            now_iso,
                            json.dumps(progress, ensure_ascii=False),
                            row["id"],
                        ),
                    )
                    conn.execute(
                        "INSERT INTO job_logs (job_id, ts, level, message) VALUES (?, ?, 'error', ?)",
                        (row["id"], now_iso, "Job interrupted: the server stopped before it finished."),
                    )
            return len(rows)
        finally:
            conn.close()

    # ------------------------------------------------------------------- logs
    def add_log(self, job_id: str, ts: str, level: str, message: str) -> int:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO job_logs (job_id, ts, level, message) VALUES (?, ?, ?, ?)",
                    (job_id, ts, level, str(message)[:4000]),
                )
                return int(cursor.lastrowid)
        finally:
            conn.close()

    def get_logs(self, job_id: str, limit: int = 200, after_id: int = 0) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if after_id:
                rows = conn.execute(
                    "SELECT id, ts, level, message FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (job_id, int(after_id), max(1, min(int(limit), 1000))),
                ).fetchall()
                return [dict(row) for row in rows]
            rows = conn.execute(
                """
                SELECT id, ts, level, message FROM (
                    SELECT id, ts, level, message FROM job_logs WHERE job_id = ? ORDER BY id DESC LIMIT ?
                ) ORDER BY id ASC
                """,
                (job_id, max(1, min(int(limit), 1000))),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # --------------------------------------------------------------- products
    def add_product(self, job_id: str, position: int, product: dict[str, Any]) -> bool:
        categories = product.get("categories") or []
        in_stock = product.get("in_stock")
        product_id = str(product.get("id"))
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO products (
                        job_id, product_id, position, title, vendor, sku, category, price, regular_price,
                        currency, in_stock, on_sale, variants_count, image, product_url, data_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        product_id,
                        int(position),
                        product.get("title") or "",
                        product.get("vendor") or "",
                        product.get("sku") or "",
                        categories[0] if categories else "",
                        product.get("price"),
                        product.get("regular_price"),
                        product.get("currency") or "",
                        (1 if in_stock else 0) if in_stock is not None else None,
                        1 if product.get("on_sale") else 0,
                        len(product.get("variants") or []),
                        product.get("featured_image") or "",
                        product.get("product_url") or "",
                        json.dumps(product, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                return cursor.rowcount > 0
        finally:
            conn.close()

    def count_products(self, job_id: str) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS c FROM products WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["c"]) if row else 0
        finally:
            conn.close()

    def product_categories(self, job_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT category AS name, COUNT(*) AS count FROM products
                WHERE job_id = ? AND category IS NOT NULL AND category != ''
                GROUP BY category ORDER BY count DESC, category COLLATE NOCASE ASC
                """,
                (job_id,),
            ).fetchall()
            return [{"name": row["name"], "count": int(row["count"])} for row in rows]
        finally:
            conn.close()

    def list_products(
        self,
        job_id: str,
        *,
        page: int = 1,
        per_page: int = 24,
        q: str = "",
        category: str = "",
        stock: str = "all",
        sort: str = "position",
    ) -> dict[str, Any]:
        per_page = max(1, min(int(per_page or 24), 100))
        page = max(1, int(page or 1))
        where = ["job_id = ?"]
        params: list[Any] = [job_id]
        q = (q or "").strip()
        if q:
            pattern = f"%{_escape_like(q)}%"
            where.append(
                "(title LIKE ? ESCAPE '\\' OR vendor LIKE ? ESCAPE '\\' OR sku LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern, pattern])
        if category:
            where.append("category = ?")
            params.append(category)
        if stock == "in":
            where.append("in_stock = 1")
        elif stock == "out":
            where.append("in_stock = 0")
        elif stock == "unknown":
            where.append("in_stock IS NULL")

        sort_map = {
            "position": "position ASC, product_id ASC",
            "price_asc": "(price IS NULL) ASC, price ASC, position ASC",
            "price_desc": "(price IS NULL) ASC, price DESC, position ASC",
            "title_asc": "title COLLATE NOCASE ASC, position ASC",
            "title_desc": "title COLLATE NOCASE DESC, position ASC",
        }
        order_by = sort_map.get(sort, sort_map["position"])
        where_sql = " AND ".join(where)

        conn = self._connect()
        try:
            total_row = conn.execute(f"SELECT COUNT(*) AS c FROM products WHERE {where_sql}", params).fetchone()
            total = int(total_row["c"]) if total_row else 0
            pages = math.ceil(total / per_page) if total else 0
            if pages and page > pages:
                page = pages
            offset = (page - 1) * per_page
            rows = conn.execute(
                f"""
                SELECT product_id, position, title, vendor, sku, category, price, regular_price, currency,
                       in_stock, on_sale, variants_count, image, product_url, data_json
                FROM products WHERE {where_sql} ORDER BY {order_by} LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()
        finally:
            conn.close()

        items: list[dict[str, Any]] = []
        for row in rows:
            stock_status = "in_stock" if row["in_stock"] == 1 else ("out_of_stock" if row["in_stock"] == 0 else "unknown")
            price_max = None
            try:
                data = json.loads(row["data_json"])
                stock_status = data.get("stock_status") or stock_status
                price_max = data.get("price_max")
            except (TypeError, ValueError):
                pass
            items.append(
                {
                    "id": row["product_id"],
                    "position": row["position"],
                    "title": row["title"],
                    "vendor": row["vendor"] or "",
                    "sku": row["sku"] or "",
                    "category": row["category"] or "",
                    "price": row["price"],
                    "price_max": price_max,
                    "regular_price": row["regular_price"],
                    "currency": row["currency"] or "",
                    "in_stock": None if row["in_stock"] is None else bool(row["in_stock"]),
                    "stock_status": stock_status,
                    "on_sale": bool(row["on_sale"]),
                    "variants_count": row["variants_count"] or 0,
                    "image": row["image"] or "",
                    "product_url": row["product_url"] or "",
                    "position": row["position"],
                }
            )
        return {
            "items": items,
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": pages,
            "categories": self.product_categories(job_id),
        }

    def get_product(self, job_id: str, product_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT data_json FROM products WHERE job_id = ? AND product_id = ?",
                (job_id, product_id),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["data_json"])
        finally:
            conn.close()

    def iter_products(self, job_id: str, batch_size: int = 200):
        """Yield decoded products in catalog order one batch at a time.

        Used by exports so large catalogs (25k+ products / 100k+ variants) never
        have to be materialised in memory all at once.
        """
        conn = self._connect()
        try:
            cursor = conn.execute(
                "SELECT data_json FROM products WHERE job_id = ? ORDER BY position ASC, product_id ASC",
                (job_id,),
            )
            size = max(1, int(batch_size))
            while True:
                rows = cursor.fetchmany(size)
                if not rows:
                    break
                for row in rows:
                    try:
                        yield json.loads(row["data_json"])
                    except (TypeError, ValueError):
                        continue
        finally:
            conn.close()

    def get_all_products(self, job_id: str) -> list[dict[str, Any]]:
        return list(self.iter_products(job_id))

    # ---------------------------------------------------------------- overview
    def overview(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            jobs_row = conn.execute(
                """
                SELECT COUNT(*) AS total_jobs,
                       COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_jobs,
                       COALESCE(SUM(CASE WHEN status IN ('queued', 'running') THEN 1 ELSE 0 END), 0) AS active_jobs,
                       COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed_jobs
                FROM jobs
                """
            ).fetchone()
            products_row = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()
            return {
                "total_jobs": int(jobs_row["total_jobs"] or 0),
                "completed_jobs": int(jobs_row["completed_jobs"] or 0),
                "active_jobs": int(jobs_row["active_jobs"] or 0),
                "failed_jobs": int(jobs_row["failed_jobs"] or 0),
                "total_products": int(products_row["c"] or 0),
            }
        finally:
            conn.close()
