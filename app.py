"""Cartograph — local web app for scraping Shopify, WooCommerce and generic storefronts."""

from __future__ import annotations

import base64
import hmac
import logging
import os
import tempfile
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
from scraper.exporter import (
    export_headers,
    iter_csv_chunks,
    iter_json_chunks,
    write_xlsx,
)
from scraper.jobs import JobManager, normalize_options, parse_bool

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def default_data_dir(environ: Any = None) -> Path:
    """Where the SQLite database lives.

    ``CARTOGRAPH_DATA_DIR`` wins. On Vercel (``VERCEL=1``) the project folder is
    read-only, so the writable OS temp folder is used instead — see README for
    what that means for persistence. Locally it stays ``./data``.
    """
    env = os.environ if environ is None else environ
    explicit = str(env.get("CARTOGRAPH_DATA_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    if env.get("VERCEL"):
        return Path(tempfile.gettempdir()) / "cartograph"
    return BASE_DIR / "data"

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
        DATA_DIR=str(default_data_dir()),
        MAX_CONTENT_LENGTH=64 * 1024,
        MAX_WORKERS=3,
        RECOVER_STALE=True,
        SEND_FILE_MAX_AGE_DEFAULT=0,
        # Serverless hosts (Vercel sets VERCEL=1) freeze the function once a
        # response is sent, so a background worker cannot finish the job there:
        # jobs run inline inside the POST request instead. Locally they stay in
        # the background pool. Force either mode with CARTOGRAPH_INLINE_JOBS=1/0.
        INLINE_JOBS=parse_bool(os.environ.get("CARTOGRAPH_INLINE_JOBS"), bool(os.environ.get("VERCEL"))),
        # Seconds an inline job may run before it stops early and keeps what it
        # has. Keep it below vercel.json's maxDuration (300s on Hobby).
        SYNC_BUDGET=os.environ.get("CARTOGRAPH_SYNC_BUDGET") or 285,
        # Optional HTTP Basic Auth for public deployments (off when unset).
        ACCESS_PASSWORD=os.environ.get("CARTOGRAPH_PASSWORD") or "",
        ACCESS_USER=os.environ.get("CARTOGRAPH_USER") or "cartograph",
    )
    if config:
        app.config.update(config)
    app.json.sort_keys = False
    app.json.ensure_ascii = False

    inline_jobs = bool(app.config.get("INLINE_JOBS"))
    try:
        sync_budget = float(app.config.get("SYNC_BUDGET") or 285)
    except (TypeError, ValueError):
        sync_budget = 285.0
    sync_budget = max(1.0, sync_budget)
    access_password = str(app.config.get("ACCESS_PASSWORD") or "")
    access_user = str(app.config.get("ACCESS_USER") or "cartograph")

    def _job_not_found() -> tuple[Response, int]:
        message = "Job not found."
        if inline_jobs:
            message = (
                "Job not found. On serverless hosting each job is stored on the instance that ran it, "
                "so it can disappear when the instance is recycled — run the scrape again."
            )
        return jsonify({"error": message, "code": "not_found"}), 404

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

    # ------------------------------------------------------------- access gate
    def _auth_challenge() -> Response:
        if request.path.startswith("/api/"):
            response = jsonify({"error": "Authentication required.", "code": "unauthorized"})
            response.status_code = 401
        else:
            response = Response("Authentication required.", status=401, mimetype="text/plain")
        response.headers["WWW-Authenticate"] = 'Basic realm="Cartograph", charset="UTF-8"'
        return response

    @app.before_request
    def require_password() -> Response | None:
        """HTTP Basic Auth, active only when CARTOGRAPH_PASSWORD is set.

        A public Vercel URL is reachable by anyone, so setting a password there
        keeps the scraper (and its server-side request ability) to yourself.
        """
        if not access_password:
            return None
        scheme, _, token = (request.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() == "basic" and token.strip():
            try:
                decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
            except Exception:
                decoded = ""
            username, sep, supplied = decoded.partition(":")
            if (
                sep
                and hmac.compare_digest(username.encode("utf-8"), access_user.encode("utf-8"))
                and hmac.compare_digest(supplied.encode("utf-8"), access_password.encode("utf-8"))
            ):
                return None
        return _auth_challenge()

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
        return jsonify({
            "status": "ok",
            "version": __version__,
            "time": utc_now(),
            "mode": "inline" if inline_jobs else "background",
        })

    @app.get("/api/overview")
    def overview() -> Response:
        data = db.overview()
        data["version"] = __version__
        data["inline_jobs"] = inline_jobs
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
        job = manager.create_job(
            options["url"],
            options,
            inline=inline_jobs,
            time_budget=sync_budget if inline_jobs else None,
        )
        # Inline (serverless) jobs have already finished when they return.
        return jsonify(_job_public(job)), (200 if inline_jobs else 202)

    @app.get("/api/jobs/<job_id>")
    def job_detail(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return _job_not_found()
        payload = _job_public(job)
        log_limit = _int_arg("log_limit", 250, 1, 1000)
        payload["logs"] = db.get_logs(job_id, limit=log_limit)
        payload["product_count"] = db.count_products(job_id)
        return jsonify(payload)

    @app.post("/api/jobs/<job_id>/cancel")
    def job_cancel(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return _job_not_found()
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
            return _job_not_found()
        try:
            new_job = manager.restart_job(
                job_id,
                inline=inline_jobs,
                time_budget=sync_budget if inline_jobs else None,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        if new_job is None:
            return _job_not_found()
        return jsonify(_job_public(new_job)), (200 if inline_jobs else 202)

    @app.delete("/api/jobs/<job_id>")
    def job_delete(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return _job_not_found()
        if job["status"] in ("queued", "running"):
            return jsonify({"error": "Cancel the running job before deleting it.", "code": "conflict"}), 409
        db.delete_job(job_id)
        return jsonify({"ok": True})

    @app.get("/api/jobs/<job_id>/products")
    def job_products(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return _job_not_found()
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
            return _job_not_found()
        product = db.get_product(job_id, product_id)
        if product is None:
            return jsonify({"error": "Product not found.", "code": "not_found"}), 404
        return jsonify(product)

    @app.get("/api/jobs/<job_id>/export")
    def job_export(job_id: str) -> Response:
        job = db.get_job(job_id)
        if job is None:
            return _job_not_found()
        product_count = db.count_products(job_id)
        try:
            fmt, mimetype, filename = export_headers(job, request.args.get("format"), product_count)
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "bad_request"}), 400
        if not product_count:
            if job["status"] in ("queued", "running"):
                message = "No products have been collected yet. Try exporting once the job has produced some results."
                return jsonify({"error": message, "code": "not_ready"}), 409
            return jsonify({"error": "This job has no products to export.", "code": "empty"}), 404

        # Exports are produced lazily and streamed in 64 KB chunks: a large
        # catalog (25k+ products / 100k+ variants) is never materialised in
        # RAM, which keeps the app responsive locally and under serverless
        # memory/response limits (Vercel caps buffered responses at 4.5 MB).
        if fmt == "xlsx":
            fd, tmp_path = tempfile.mkstemp(prefix="cartograph-export-", suffix=".xlsx")
            os.close(fd)

            def _remove_temp() -> None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

            try:
                write_xlsx(job, lambda: db.iter_products(job_id), product_count, tmp_path)
            except Exception:
                _remove_temp()
                raise

            def _file_chunks():
                try:
                    with open(tmp_path, "rb") as handle:
                        while True:
                            chunk = handle.read(64 * 1024)
                            if not chunk:
                                break
                            yield chunk
                finally:
                    _remove_temp()

            body = _file_chunks()
            response = Response(body, mimetype=mimetype)
            response.call_on_close(_remove_temp)
        elif fmt == "csv":
            response = Response(iter_csv_chunks(lambda: db.iter_products(job_id)), mimetype=mimetype)
        else:
            response = Response(
                iter_json_chunks(job, lambda: db.iter_products(job_id), product_count),
                mimetype=mimetype,
            )
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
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
