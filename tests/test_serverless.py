"""Tests for the serverless (Vercel) deployment mode and optional access gate.

On Vercel the function is frozen once a response is sent, so jobs run inline
inside ``POST /api/jobs`` (bounded by a time budget) instead of a background
thread pool, and the data folder defaults to the writable OS temp directory.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# ``tests.helpers`` points CARTOGRAPH_DATA_DIR at a temp folder on import, so the
# module-level ``app`` never touches the real ./data directory.
import app as app_module
from tests.helpers import FakeStore
from tests.test_integration import HTML_HEADERS, RobotsSite, ShopifySite, WooSite, woo_catalog_page


def basic_auth(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": "Basic " + token}


class InlineJobsTestCase(unittest.TestCase):
    """App configured the way it runs on Vercel: inline jobs, temp storage."""

    SYNC_BUDGET = 30.0

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cartograph-vercel-")
        self._build_app()

    def _build_app(self, **overrides) -> None:
        config = {
            "DATA_DIR": self.tmpdir,
            "RECOVER_STALE": False,
            "TESTING": True,
            "INLINE_JOBS": True,
            "SYNC_BUDGET": self.SYNC_BUDGET,
        }
        config.update(overrides)
        self.flask_app = app_module.create_app(config)
        self.client = self.flask_app.test_client()
        self.manager = self.flask_app.extensions["manager"]
        self._stores: list[FakeStore] = []

    def tearDown(self) -> None:
        self.manager.shutdown(wait=True)
        for store in self._stores:
            store.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def track(self, store: FakeStore) -> FakeStore:
        self._stores.append(store)
        return store

    def start_job(self, payload: dict) -> dict:
        response = self.client.post("/api/jobs", json=payload)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()


class InlineJobsTests(InlineJobsTestCase):
    def test_mode_is_reported_by_health_and_overview(self) -> None:
        health = self.client.get("/api/health").get_json()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["mode"], "inline")
        self.assertTrue(self.client.get("/api/overview").get_json()["inline_jobs"])

    def test_post_runs_shopify_job_to_completion_before_responding(self) -> None:
        site = ShopifySite()
        self.track(site.store)
        base = site.store.base

        started = time.monotonic()
        created = self.start_job({"url": base, "platform": "auto", "delay": 0})
        elapsed = time.monotonic() - started

        # No "queued" hand-off: the response already carries the finished job.
        self.assertEqual(created["status"], "completed", created.get("error"))
        self.assertEqual(created["platform"], "shopify")
        self.assertEqual(created["method"], "products_json")
        self.assertEqual(created["store_name"], "Pine & Peak")
        self.assertEqual(created["currency"], "USD")
        self.assertEqual(created["stats"]["products"], 3)
        self.assertEqual(created["stats"]["variants"], 5)
        self.assertEqual(created["progress"]["phase"], "done")
        self.assertIsNotNone(created["started_at"])
        self.assertIsNotNone(created["finished_at"])
        self.assertGreaterEqual(elapsed, 0.0)

        detail = self.client.get(f"/api/jobs/{created['id']}").get_json()
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["product_count"], 3)
        messages = " | ".join(entry["message"] for entry in detail["logs"])
        self.assertIn("Starting scrape", messages)
        self.assertIn("Scrape complete — 3 products", messages)

        listing = self.client.get(f"/api/jobs/{created['id']}/products").get_json()
        self.assertEqual(listing["total"], 3)
        self.assertEqual(listing["items"][0]["title"], "Trail Pack 30L")

        detail_product = self.client.get(f"/api/jobs/{created['id']}/products/1001")
        self.assertEqual(detail_product.status_code, 200)
        self.assertEqual(len(detail_product.get_json()["variants"]), 3)

        for fmt, needle in (("csv", b"Trail Pack 30L"), ("json", b'"products"'), ("xlsx", b"PK")):
            export = self.client.get(f"/api/jobs/{created['id']}/export", query_string={"format": fmt})
            self.assertEqual(export.status_code, 200, fmt)
            body = export.get_data()
            self.assertIn(needle, body, fmt)
            self.assertIn("attachment; filename=", export.headers["Content-Disposition"])
            export.close()

        # The job is listed in history like any other.
        jobs = self.client.get("/api/jobs").get_json()["jobs"]
        self.assertEqual([j["id"] for j in jobs], [created["id"]])

    def test_inline_rerun_returns_finished_job_and_keeps_settings(self) -> None:
        site = ShopifySite()
        self.track(site.store)
        first = self.start_job({"url": site.store.base, "delay": 0, "max_products": 2})
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["stats"]["products"], 2)

        response = self.client.post(f"/api/jobs/{first['id']}/rerun")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        second = response.get_json()
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["status"], "completed", second.get("error"))
        self.assertEqual(second["stats"]["products"], 2)
        self.assertEqual(second["settings"]["max_products"], 2)
        self.assertEqual(self.client.get(f"/api/jobs/{second['id']}").get_json()["product_count"], 2)

    def test_inline_failed_job_is_returned_as_failed(self) -> None:
        site = RobotsSite()
        self.track(site.store)
        job = self.start_job({"url": site.store.base})
        self.assertEqual(job["status"], "failed")
        self.assertIn("robots.txt", job["error"])
        detail = self.client.get(f"/api/jobs/{job['id']}").get_json()
        self.assertEqual(detail["product_count"], 0)

        export = self.client.get(f"/api/jobs/{job['id']}/export", query_string={"format": "csv"})
        self.assertEqual(export.status_code, 404)
        self.assertEqual(export.get_json()["code"], "empty")

        # Finished jobs can still be deleted inline.
        deleted = self.client.delete(f"/api/jobs/{job['id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get("/api/jobs").get_json()["jobs"], [])

    def test_missing_job_explains_ephemeral_serverless_storage(self) -> None:
        response = self.client.get("/api/jobs/does-not-exist")
        self.assertEqual(response.status_code, 404)
        data = response.get_json()
        self.assertEqual(data["code"], "not_found")
        self.assertIn("serverless", data["error"].lower())
        self.assertIn("run the scrape again", data["error"].lower())
        # Every job-scoped endpoint uses the same explanation.
        for method, path in (
            ("post", "/api/jobs/does-not-exist/cancel"),
            ("post", "/api/jobs/does-not-exist/rerun"),
            ("delete", "/api/jobs/does-not-exist"),
            ("get", "/api/jobs/does-not-exist/products"),
            ("get", "/api/jobs/does-not-exist/products/1"),
            ("get", "/api/jobs/does-not-exist/export?format=csv"),
        ):
            resp = getattr(self.client, method)(path)
            self.assertEqual(resp.status_code, 404, path)
            self.assertEqual(resp.get_json()["code"], "not_found", path)
            self.assertIn("serverless", resp.get_json()["error"].lower(), path)

    def test_request_validation_still_applies_inline(self) -> None:
        response = self.client.post("/api/jobs", json={"url": "ftp://example.com"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["code"], "bad_request")
        self.assertEqual(self.client.get("/api/jobs").get_json()["jobs"], [])


class SlowWooSite(WooSite):
    """WooCommerce HTML-only store whose product pages take a moment to answer."""

    PAGE_SECONDS = 0.4

    def __init__(self, block_wp_json: bool = False, product_count: int = 3) -> None:
        super().__init__(block_wp_json=block_wp_json)
        self.product_count = product_count

    def _slow_product_page(self, index: int) -> str:
        return woo_catalog_page(
            pid=700 + index,
            title=f"Slow Product {index}",
            price_markup='<span class="woocommerce-Price-amount amount">$25.00</span>',
            sku=f"SLOW-{index}",
            offer={
                "@type": "Offer",
                "price": "25.00",
                "priceCurrency": "USD",
                "availability": "https://schema.org/InStock",
            },
            categories=("Tableware",),
            description="<p>Deliberately slow product page.</p>",
        )

    def _handle(self, method: str, path: str, query: dict[str, list[str]], body: bytes):
        base = self.store.base
        if path == "/wp-sitemap-posts-product-1.xml":
            locs = [f"{base}/product/slow-{i}/" for i in range(1, self.product_count + 1)]
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
                + "</urlset>"
            )
            return 200, {"Content-Type": "application/xml"}, xml
        if path.startswith("/product/slow-"):
            slug = path.rstrip("/").rsplit("/", 1)[-1]
            try:
                index = int(slug.split("-")[-1])
            except ValueError:
                return 404, HTML_HEADERS, "<html><body>Not found</body></html>"
            time.sleep(self.PAGE_SECONDS)
            return 200, HTML_HEADERS, self._slow_product_page(index)
        return super()._handle(method, path, query, body)


class InlineBudgetTests(InlineJobsTestCase):
    SYNC_BUDGET = 2.6

    def test_time_budget_stops_early_and_keeps_partial_results(self) -> None:
        site = SlowWooSite(block_wp_json=True, product_count=8)
        self.track(site.store)

        job = self.start_job({"url": site.store.base, "delay": 0, "platform": "woocommerce"})

        self.assertEqual(job["status"], "cancelled")
        self.assertIsNone(job["error"])
        collected = job["stats"]["products"]
        self.assertGreaterEqual(collected, 1, "expected at least one product before the budget ran out")
        self.assertLess(collected, 8, "the crawl should have been stopped before the last product")
        self.assertEqual(job["progress"]["phase"], "cancelled")
        self.assertIn("Time limit reached", job["progress"]["message"])

        detail = self.client.get(f"/api/jobs/{job['id']}").get_json()
        self.assertEqual(detail["product_count"], collected)
        messages = " | ".join(entry["message"] for entry in detail["logs"])
        self.assertIn("Time limit reached", messages)
        self.assertIn("stopped early and kept", messages)
        self.assertNotIn("cancelled by user", messages.lower())

        listing = self.client.get(f"/api/jobs/{job['id']}/products").get_json()
        self.assertEqual(listing["job_status"], "cancelled")
        self.assertEqual(listing["total"], collected)

        # Partial results stay downloadable.
        export = self.client.get(f"/api/jobs/{job['id']}/export", query_string={"format": "csv"})
        self.assertEqual(export.status_code, 200)
        rows = export.get_data().decode("utf-8-sig").strip().splitlines()
        self.assertGreaterEqual(len(rows), collected + 1)
        export.close()

    def test_generous_budget_lets_the_same_store_finish(self) -> None:
        self.manager.shutdown(wait=True)
        self._build_app(SYNC_BUDGET=30)
        site = SlowWooSite(block_wp_json=True)
        self.track(site.store)

        job = self.start_job({"url": site.store.base, "delay": 0, "platform": "woocommerce"})
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["stats"]["products"], 3)
        detail = self.client.get(f"/api/jobs/{job['id']}").get_json()
        messages = " | ".join(entry["message"] for entry in detail["logs"])
        self.assertNotIn("Time limit reached", messages)


class AccessGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cartograph-auth-")
        self._apps: list = []
        self._build_app({})
        self._build_app({"CARTOGRAPH_PASSWORD": "s3cret-pass", "CARTOGRAPH_USER": "owner"})

    def _build_app(self, env_overrides: dict[str, str], config: dict | None = None) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("VERCEL", "CARTOGRAPH_PASSWORD", "CARTOGRAPH_USER", "CARTOGRAPH_INLINE_JOBS")}
        env.update(env_overrides)
        with mock.patch.dict(os.environ, env, clear=True):
            flask_app = app_module.create_app({"DATA_DIR": self.tmpdir, "RECOVER_STALE": False, "TESTING": True, "MAX_WORKERS": 1, **(config or {})})
        self._apps.append(flask_app)
        return flask_app

    def tearDown(self) -> None:
        for flask_app in self._apps:
            flask_app.extensions["manager"].shutdown(wait=True)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_open_by_default_when_no_password_is_set(self) -> None:
        client = self._apps[0].test_client()
        for path in ("/", "/api/health", "/api/overview", "/api/jobs"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            response.close()

    def test_pages_and_api_require_basic_auth_when_password_is_set(self) -> None:
        client = self._apps[1].test_client()

        page = client.get("/")
        self.assertEqual(page.status_code, 401)
        self.assertEqual(page.mimetype, "text/plain")
        self.assertEqual(page.headers["WWW-Authenticate"], 'Basic realm="Cartograph", charset="UTF-8"')
        self.assertIn("Authentication required", page.get_data(as_text=True))
        self.assertEqual(page.headers["X-Content-Type-Options"], "nosniff")

        api = client.get("/api/overview")
        self.assertEqual(api.status_code, 401)
        self.assertEqual(api.mimetype, "application/json")
        self.assertEqual(api.get_json(), {"error": "Authentication required.", "code": "unauthorized"})
        self.assertEqual(api.headers["WWW-Authenticate"], 'Basic realm="Cartograph", charset="UTF-8"')

        for path in ("/api/health", "/api/jobs", "/static/js/app.js", "/static/css/styles.css", "/favicon.ico"):
            response = client.get(path)
            self.assertEqual(response.status_code, 401, path)
            response.close()

        # A rejected POST must not create a job (nor start a scrape).
        refused = client.post("/api/jobs", json={"url": "http://127.0.0.1:9"})
        self.assertEqual(refused.status_code, 401)
        self.assertEqual(refused.get_json()["code"], "unauthorized")

        bad_headers = [
            {},
            {"Authorization": "Bearer something"},
            {"Authorization": "Basic"},
            {"Authorization": "Basic !!!not-base64!!!"},
            {"Authorization": "Basic " + base64.b64encode(b"nocolonhere").decode("ascii")},
            basic_auth("owner", "wrong-password"),
            basic_auth("wrong-user", "s3cret-pass"),
            basic_auth("", "s3cret-pass"),
        ]
        for headers in bad_headers:
            response = client.get("/api/jobs", headers=headers)
            self.assertEqual(response.status_code, 401, headers)
            response.close()

        # Valid credentials (scheme is case-insensitive) unlock pages, API and assets.
        good = basic_auth("owner", "s3cret-pass")
        self.assertEqual(client.get("/api/health", headers=good).status_code, 200)
        overview = client.get("/api/overview", headers=good)
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.get_json()["total_jobs"], 0)
        self.assertEqual(client.get("/api/jobs", headers={"Authorization": "basic " + good["Authorization"].split(" ", 1)[1]}).get_json(), {"jobs": []})
        for path in ("/", "/static/js/app.js", "/static/css/styles.css", "/favicon.ico"):
            response = client.get(path, headers=good)
            self.assertEqual(response.status_code, 200, path)
            response.close()

    def test_default_username_and_non_ascii_password(self) -> None:
        flask_app = self._build_app({"CARTOGRAPH_PASSWORD": "pässwörd-✓"})
        client = flask_app.test_client()
        self.assertEqual(client.get("/api/health", headers=basic_auth("cartograph", "pässwörd-✓")).status_code, 200)
        self.assertEqual(client.get("/api/health", headers=basic_auth("cartograph", "pässwörd-x")).status_code, 401)

    def test_protected_inline_boss_flow(self) -> None:
        """A password-protected inline app scrapes only when credentials are supplied."""
        flask_app = self._build_app({"CARTOGRAPH_PASSWORD": "pw"}, {"INLINE_JOBS": True, "SYNC_BUDGET": 30})
        client = flask_app.test_client()
        site = ShopifySite()
        try:
            refused = client.post("/api/jobs", json={"url": site.store.base, "delay": 0})
            self.assertEqual(refused.status_code, 401)
            self.assertEqual(client.get("/api/jobs", headers=basic_auth("cartograph", "pw")).get_json()["jobs"], [])

            done = client.post("/api/jobs", json={"url": site.store.base, "delay": 0}, headers=basic_auth("cartograph", "pw"))
            self.assertEqual(done.status_code, 200)
            self.assertEqual(done.get_json()["status"], "completed")
            self.assertEqual(done.get_json()["stats"]["products"], 3)
        finally:
            site.store.close()


class DeployConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cartograph-cfg-")
        self._managers: list = []

    def tearDown(self) -> None:
        for manager in self._managers:
            manager.shutdown(wait=True)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _env_without(self, *names: str) -> dict[str, str]:
        skip = set(names) | {"CARTOGRAPH_DATA_DIR", "CARTOGRAPH_INLINE_JOBS", "CARTOGRAPH_SYNC_BUDGET", "CARTOGRAPH_PASSWORD", "CARTOGRAPH_USER", "VERCEL"}
        return {k: v for k, v in os.environ.items() if k not in skip}

    def test_default_data_dir_prefers_env_then_temp_on_vercel_then_project(self) -> None:
        local = app_module.default_data_dir({})
        self.assertEqual(local, app_module.BASE_DIR / "data")

        on_vercel = app_module.default_data_dir({"VERCEL": "1"})
        self.assertEqual(on_vercel, Path(tempfile.gettempdir()) / "cartograph")
        self.assertNotIn(str(app_module.BASE_DIR), str(on_vercel))

        explicit = app_module.default_data_dir({"VERCEL": "1", "CARTOGRAPH_DATA_DIR": "/custom/place"})
        self.assertEqual(explicit, Path("/custom/place"))

    def test_vercel_env_switches_to_inline_jobs_and_temp_storage(self) -> None:
        with mock.patch("tempfile.gettempdir", return_value=self.tmpdir):
            with mock.patch.dict(os.environ, self._env_without("VERCEL") | {"VERCEL": "1"}, clear=True):
                flask_app = app_module.create_app({"RECOVER_STALE": False, "TESTING": True})
        self._managers.append(flask_app.extensions["manager"])
        self.assertEqual(flask_app.config["INLINE_JOBS"], True)
        self.assertEqual(flask_app.config["DATA_DIR"], str(Path(self.tmpdir) / "cartograph"))
        self.assertEqual(float(flask_app.config["SYNC_BUDGET"]), 285.0)
        client = flask_app.test_client()
        self.assertEqual(client.get("/api/health").get_json()["mode"], "inline")
        # The database really was created under the temp folder.
        self.assertTrue((Path(self.tmpdir) / "cartograph" / "cartograph.db").exists())

    def test_inline_mode_can_be_forced_or_disabled_by_env(self) -> None:
        base = self._env_without()
        with mock.patch.dict(os.environ, base | {"VERCEL": "1", "CARTOGRAPH_INLINE_JOBS": "0", "CARTOGRAPH_DATA_DIR": self.tmpdir}, clear=True):
            off = app_module.create_app({"RECOVER_STALE": False, "TESTING": True})
        self._managers.append(off.extensions["manager"])
        self.assertFalse(off.config["INLINE_JOBS"])
        self.assertEqual(off.test_client().get("/api/health").get_json()["mode"], "background")

        with mock.patch.dict(os.environ, base | {"CARTOGRAPH_INLINE_JOBS": "1", "CARTOGRAPH_DATA_DIR": self.tmpdir, "CARTOGRAPH_SYNC_BUDGET": "120"}, clear=True):
            on = app_module.create_app({"RECOVER_STALE": False, "TESTING": True})
        self._managers.append(on.extensions["manager"])
        self.assertTrue(on.config["INLINE_JOBS"])
        self.assertEqual(float(on.config["SYNC_BUDGET"]), 120.0)
        self.assertEqual(on.test_client().get("/api/health").get_json()["mode"], "inline")

    def test_bad_sync_budget_falls_back_to_default(self) -> None:
        env = self._env_without() | {"CARTOGRAPH_INLINE_JOBS": "1", "CARTOGRAPH_DATA_DIR": self.tmpdir, "CARTOGRAPH_SYNC_BUDGET": "soon"}
        with mock.patch.dict(os.environ, env, clear=True):
            flask_app = app_module.create_app({"RECOVER_STALE": False, "TESTING": True})
        self._managers.append(flask_app.extensions["manager"])
        self.assertTrue(flask_app.config["INLINE_JOBS"])

    def test_vercel_json_matches_the_app_layout(self) -> None:
        root = app_module.BASE_DIR
        config = json.loads((root / "vercel.json").read_text(encoding="utf-8"))
        self.assertEqual(config["framework"], "flask")
        fn = config["functions"]["app.py"]
        # 300s is the Hobby ceiling with Fluid compute; the in-request budget (285s) stays below it.
        self.assertEqual(fn["maxDuration"], 300)
        self.assertLessEqual(float(app_module.create_app({"DATA_DIR": self.tmpdir, "RECOVER_STALE": False, "TESTING": True}).config["SYNC_BUDGET"]), fn["maxDuration"])
        self._managers.append(app_module.app.extensions["manager"])  # module-level app created on import
        excluded = fn["excludeFiles"]
        self.assertIn("tests/**", excluded)
        self.assertIn(".venv/**", excluded)
        # static/ must stay in the bundle: Flask serves the SPA assets from there.
        self.assertNotIn("static/**", excluded)

        ignore = (root / ".vercelignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".venv/", ignore)
        self.assertIn("tests/", ignore)
        self.assertNotIn("static/", ignore)
        self.assertTrue((root / ".python-version").read_text(encoding="utf-8").strip().startswith("3.12"))
        self.assertTrue((root / "requirements.txt").exists())


if __name__ == "__main__":
    unittest.main()
