"""Shared test helpers: a tiny scriptable HTTP server used as a fake storefront."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit


class FakeStore:
    """Serve scripted routes from a background thread on an ephemeral localhost port.

    ``route`` receives ``(method, path, query, body)`` where ``query`` is a
    ``parse_qs`` dict and must return ``(status, headers, body)``. ``body`` may be
    ``str``/``bytes`` (sent as-is), or any other object (JSON-encoded).
    """

    def __init__(self, route: Callable[[str, str, dict[str, list[str]], bytes], tuple[int, dict[str, str], Any]]) -> None:
        self.route = route
        self.requests: list[tuple[str, str, dict[str, list[str]]]] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silence test output
                return

            def _handle(self) -> None:
                parts = urlsplit(self.path)
                query = parse_qs(parts.query, keep_blank_values=True)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.requests.append((self.command, parts.path, query))
                try:
                    status, headers, payload = outer.route(self.command, parts.path, query, body)
                except Exception as exc:  # pragma: no cover - debugging aid
                    status, headers, payload = 500, {}, f"fake store error: {exc!r}"
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    headers = {"Content-Type": "application/json; charset=utf-8", **headers}
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                else:
                    data = payload or b""
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = _handle
            do_POST = _handle
            do_HEAD = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def requested_paths(self) -> list[str]:
        with self._lock:
            return [path for _, path, _ in self.requests]

    def close(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=3)

    def __enter__(self) -> "FakeStore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def html_page(title: str, body: str, *, head: str = "", html_attrs: str = "", body_attrs: str = "") -> str:
    return (
        "<!doctype html><html lang=\"en\" " + html_attrs + "><head><meta charset=\"utf-8\">"
        "<title>" + title + "</title>" + head + "</head><body " + body_attrs + ">" + body + "</body></html>"
    )


def jsonld_script(data: Any) -> str:
    """A JSON-LD script block; ``</`` is escaped the way WordPress does it."""
    raw = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return '<script type="application/ld+json">' + raw + "</script>"


def temp_data_dir() -> str:
    return tempfile.mkdtemp(prefix="cartograph-test-")


def wait_for(predicate: Callable[[], bool], timeout: float = 15.0, interval: float = 0.04) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# Keep the module-level Flask app created on import away from the real data directory.
os.environ.setdefault("CARTOGRAPH_DATA_DIR", temp_data_dir())
