"""Cartograph — local web app for scraping Shopify, WooCommerce and generic storefronts."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from scraper import __version__
from scraper.common import (
    METHOD_LABELS,
    PLATFORM_LABELS,
    RobotsDisallowed,
    ScrapeError,
    domain_from_url,
    normalize_url,
    utc_now,
)
from scraper.db import Database
from scraper.detect import VALID_PLATFORMS, detect_store
from scraper.exporter import export_job
from scraper.jobs import JobManager, normalize_options, parse_bool

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s")


def _job_public(job: dict[str, Any]) -> dict[str, Any]:
    platform = job.get("platform") or ""
    method = job.get("method") or ""
    return {
        "id": job["id"],
        "url": job.get("url") or "",
        "store_url": job.get("store_url") or "",
        "store_name": job.get("store_name") or domain_from_url(job.get("url") or ""),
        "domain": domain_from_url(job.get("url") or ""),
        "platform": platform,
        "platform_label": PLATFORM_LABELS.get(platform, platform),
        "requested_platform": job.get("requested_platform") or "auto",
        "method": method,
        "method_label": METHOD_LABELS.get(method, method),
        "currency": job.get("currency") or "",
        "status": job.get("status") or "queued",
        "progress": job.get("progress") or {},
        "stats": job.get("stats") or {},
        "settings": job.get("settings") or {},
        "error": job.get("error"),
        "cancel_requested": bool(job.get("cancel_requested")),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "updated_at": job.get("updated_at"),
    }


def _int_arg(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = request.args.get(name)
    try:
        value = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(
        __name__,
        static_folder=str(STATIC_DIR),
        static_url_path="/static",
    )
    app.config.from_mapping(
        DATA_DIR=os.environ.get("CARTOGRAPH_DATA_DIR", str(BASE_DIR / "data")),
        MAX_CONTENT_LENGTH=64 * 1024,
        MAX_WORKERS=3,
        RECOVER_STALE=True,
        SEND_FILE_MAX_AGE_DEFAULT=0,
    )
    if config:
        app.config.update(config)
    app.json.sort_keys = False
    app.json.ensure_ascii = False

    data_dir = Path(app.config["DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(data_dir / "cartograph.db")
    manager = JobManager(
        db,
        max_workers=int(app.config.get("MAX_WORKERS", 3)),
        recover_stale=bool(app.config.get("RECOVER_STALE", True)),
    )
    app.extensions["db"] = db
    app.extensions["manager"] = manager

    # ----------------------------------------------------------------- headers
    @app.after_request
    def add_security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob: https: http:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
            "font-src 'self' data:; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        if request.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # ------------------------------------------------------------------- pages
    @app.get("/")
    def index() -> Response:
        response = send_from_directory(STATIC_DIR, "index.html")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return send_from_directory(STATIC_DIR, "favicon.svg", mimetype="image/svg+xml")

    # --------------------------------------------------------------------- API
    @app.get("/api/health")
    def health() -> Response:
        return jsonify({"status": "ok", "version": __version__, "time": utc_now()})

    @app.get("/api/overview")
    def overview() -> Response:
        data = db.overview()
        data["version"] = __version__
        return jsonify(data)

    @app.post("/api/detect")
    def detect() -> Response:
        data = request.get_json(silent=True) or {}
        try:
            url = normalize_url(data.get("url"))
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        platform = str(data.get("platform") or "auto").strip().lower()
        if platform not in VALID_PLATFORMS:
            return jsonify({"error": "Platform must be auto, shopify, woocommerce or generic.", "code": "bad_request"}), 400
        respect_robots = parse_bool(data.get("respect_robots"), True)
        try:
            result = detect_store(url, platform=platform, respect_robots=respect_robots)
            return jsonify(result)
        except RobotsDisallowed as exc:
            return jsonify({"error": str(exc), "code": "robots_disallowed"}), 422
        except ScrapeError as exc:
            return jsonify({"error": str(exc), "code": exc.code}), 422
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400

    @app.route("/api/jobs", methods=["GET", "POST"])
    def jobs_collection() -> Response:
        if request.method == "GET":
            limit = _int_arg("limit", 50, 1, 200)
            jobs = [_job_public(job) for job in db.list_jobs(limit)]
            return jsonify({"jobs": jobs})
        data = request.get_json(silent=True) or {}
        try:
            options = normalize_options(data)
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        job = manager.create_job(options["url"], options)
        return jsonify(_job_public(job)), 202

    @app.get("/api/jobs/<job_id>")
    def job_detail(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        payload = _job_public(job)
        log_limit = _int_arg("log_limit", 250, 1, 1000)
        payload["logs"] = db.get_logs(job_id, limit=log_limit)
        payload["product_count"] = db.count_products(job_id)
        return jsonify(payload)

    @app.post("/api/jobs/<job_id>/cancel")
    def job_cancel(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        if job["status"] not in ("queued", "running"):
            return jsonify({"error": "This job has already finished.", "code": "conflict"}), 409
        manager.cancel_job(job_id)
        updated = db.get_job(job_id) or job
        payload = _job_public(updated)
        payload["logs"] = db.get_logs(job_id, limit=250)
        payload["product_count"] = db.count_products(job_id)
        return jsonify(payload)

    @app.post("/api/jobs/<job_id>/rerun")
    def job_rerun(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        try:
            new_job = manager.restart_job(job_id)
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        if new_job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        return jsonify(_job_public(new_job)), 202

    @app.delete("/api/jobs/<job_id>")
    def job_delete(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        if job["status"] in ("queued", "running"):
            return jsonify({"error": "Cancel the running job before deleting it.", "code": "conflict"}), 409
        db.delete_job(job_id)
        return jsonify({"ok": True})

    @app.get("/api/jobs/<job_id>/products")
    def job_products(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        stock = request.args.get("stock", "all")
        if stock not in ("all", "in", "out", "unknown"):
            stock = "all"
        sort = request.args.get("sort", "position")
        if sort not in ("position", "price_asc", "price_desc", "title_asc", "title_desc"):
            sort = "position"
        result = db.list_products(
            job_id,
            page=_int_arg("page", 1, 1),
            per_page=_int_arg("per_page", 15, 1, 100),
            q=(request.args.get("q") or "")[:200],
            category=(request.args.get("category") or "")[:200],
            stock=stock,
            sort=sort,
        )
        result["job_status"] = job["status"]
        return jsonify(result)

    @app.get("/api/jobs/<job_id>/products/<path:product_id>")
    def job_product_detail(job_id: str, product_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        product = db.get_product(job_id, product_id)
        if product is None:
            return jsonify({"error": "Product not found.", "code": "not_found"}), 404
        return jsonify(product)

    @app.get("/api/jobs/<job_id>/export")
    def job_export(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found.", "code": "not_found"}), 404
        fmt = (request.args.get("format") or "csv").strip().lower()
        if fmt not in ("csv", "json", "xlsx"):
            return jsonify({"error": "Unsupported export format. Choose csv, json or xlsx.", "code": "bad_request"}), 400
        products = db.get_all_products(job_id)
        if not products:
            if job["status"] in ("queued", "running"):
                message = "No products have been collected yet. Try exporting once the job has produced some results."
                return jsonify({"error": message, "code": "not_ready"}), 409
            return jsonify({"error": "This job has no products to export.", "code": "empty"}), 404
        try:
            data, mimetype, filename = export_job(job, products, fmt)
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        response = Response(data, mimetype=mimetype)
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Content-Length"] = str(len(data))
        response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------ error handlers
    @app.errorhandler(HTTPException)
    def handle_http_exception(error: HTTPException) -> Response | tuple[Response, int]:
        if request.path.startswith("/api/"):
            messages = {
                404: "Not found.",
                405: "Method not allowed.",
                413: "Request body is too large.",
            }
            return jsonify({"error": messages.get(error.code or 500, error.description or "Request failed."), "code": "http_error"}), error.code or 500
        return error

    @app.errorhandler(Exception)
    def handle_unexpected(error: Exception) -> tuple[Response, int]:
        app.logger.exception("Unhandled error on %s", request.path)
        if request.path.startswith("/api/"):
            return jsonify({"error": "Something went wrong on the server. Please try again.", "code": "server_error"}), 500
        return jsonify({"error": "Something went wrong."}), 500

    return app


app = create_app()


def main() -> None:
    host = os.environ.get("CARTOGRAPH_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    banner_host = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    print("")
    print("  Cartograph — e-commerce catalog scraper")
    print(f"  Open http://{banner_host}:{port} in your browser")
    print("  Press Ctrl+C to stop")
    print("")
    try:
        from waitress import serve

        serve(app, host=host, port=port, threads=8, ident="Cartograph")
    except ImportError:
        app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
