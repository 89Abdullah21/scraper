"""Polite HTTP fetching: robots.txt checks, delays, retries and cancellation."""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx

from .common import (
    DEFAULT_USER_AGENT,
    BlockedError,
    JobCancelled,
    NotFoundError,
    RateLimitedError,
    RobotsDisallowed,
    ScrapeError,
    clean_text,
    domain_from_url,
    path_and_query,
    store_origin,
)
from .robots import RobotsRules, RobotsUnavailable

LogFn = Callable[[str, str], None]
CancelFn = Callable[[], None]


class HttpFetcher:
    """A single-job HTTP client.

    Every instance is used by one worker thread, so per-instance caches and
    timing do not need locking.
    """

    def __init__(
        self,
        user_agent: str | None = None,
        delay: float = 0.4,
        respect_robots: bool = True,
        timeout: float = 25.0,
        max_retries: int = 2,
        log: LogFn | None = None,
        cancel_check: CancelFn | None = None,
        bot_token: str = "CartographBot",
    ) -> None:
        self.user_agent = (user_agent or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT
        self.delay = max(0.0, min(float(delay or 0.0), 30.0))
        self.respect_robots = bool(respect_robots)
        self.timeout = max(5.0, min(float(timeout or 25.0), 120.0))
        self.max_retries = max(0, min(int(max_retries), 4))
        self.bot_token = bot_token
        self._log: LogFn = log or (lambda level, message: None)
        self._cancel_check: CancelFn = cancel_check or (lambda: None)
        self._last_request_at = 0.0
        self._robots_cache: dict[str, RobotsRules] = {}
        self._closed = False

        self._client = httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(self.timeout, connect=min(10.0, self.timeout)),
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
                "Accept-Language": "en-US,en;q=0.9",
            },
            limits=httpx.Limits(max_connections=5, max_keepalive_connections=5),
        )

    # ------------------------------------------------------------------ timing
    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self._cancel_check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.2))

    def _effective_delay(self, origin: str | None = None) -> float:
        delay = self.delay
        if origin and origin in self._robots_cache:
            crawl_delay = self._robots_cache[origin].crawl_delay
            if crawl_delay:
                delay = max(delay, crawl_delay)
        return min(delay, 15.0)

    def _wait_for_slot(self, origin: str | None = None) -> None:
        delay = self._effective_delay(origin)
        if delay <= 0 or self._last_request_at <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        remaining = delay - elapsed
        if remaining > 0:
            self._sleep(remaining)

    # ------------------------------------------------------------------ robots
    def _load_robots(self, origin: str) -> RobotsRules:
        robots_url = origin + "/robots.txt"
        try:
            response = self._request_raw(
                "GET",
                robots_url,
                retries=0,
                timeout=min(10.0, self.timeout),
                allow_status={401, 403, 404, 410, 429, 500, 502, 503, 504},
                respect_robots_override=False,
            )
            if response.status_code == 200 and len(response.content) <= 2_000_000:
                content_type = response.headers.get("content-type", "").lower()
                if "html" in content_type and "<html" in response.text[:500].lower():
                    # Soft-404 page returned with 200: treat as no robots file.
                    return RobotsUnavailable(self.bot_token)
                return RobotsRules(response.text, self.bot_token)
            return RobotsUnavailable(self.bot_token)
        except JobCancelled:
            raise
        except Exception as exc:  # network error while fetching robots.txt
            self._log("debug", f"robots.txt unavailable for {origin} ({exc}); continuing without restrictions.")
            return RobotsUnavailable(self.bot_token)

    def robots_rules(self, url: str) -> RobotsRules:
        origin = store_origin(url)
        if origin not in self._robots_cache:
            self._robots_cache[origin] = self._load_robots(origin)
        return self._robots_cache[origin]

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        return self.robots_rules(url).is_allowed(url)

    def sitemaps(self, store_url: str) -> list[str]:
        origin = store_origin(store_url)
        return list(self.robots_rules(origin).sitemaps)

    # ------------------------------------------------------------------ requests
    def _retry_after_seconds(self, response: httpx.Response, fallback: float) -> float:
        header = response.headers.get("retry-after")
        if header:
            try:
                return max(0.0, min(float(header), 8.0))
            except ValueError:
                pass
        return fallback

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        allow_status: set[int] | None = None,
        respect_robots_override: bool = True,
    ) -> httpx.Response:
        if self._closed:
            raise ScrapeError("HTTP client is closed.")
        attempts = self.max_retries if retries is None else max(0, retries)
        allowed_status = allow_status or set()
        origin = store_origin(url)
        full_url = str(httpx.URL(url, params=params)) if params else url
        domain = domain_from_url(url)

        if (
            respect_robots_override
            and self.respect_robots
            and not self.allowed(full_url)
        ):
            raise RobotsDisallowed(
                f"robots.txt disallows {path_and_query(full_url)} on {domain}. "
                "Turn off 'Respect robots.txt' only if you have permission to scrape this site."
            )

        for attempt in range(attempts + 1):
            self._cancel_check()
            self._wait_for_slot(origin)
            try:
                response = self._client.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout or self.timeout,
                )
            except httpx.TimeoutException as exc:
                self._last_request_at = time.monotonic()
                if attempt < attempts:
                    self._log("debug", f"Request timed out; retrying ({attempt + 1}/{attempts})…")
                    self._sleep(1.2 * (attempt + 1))
                    continue
                raise ScrapeError(
                    f"Timed out while contacting {domain}. The store may be slow or unreachable."
                ) from exc
            except httpx.RequestError as exc:
                self._last_request_at = time.monotonic()
                if attempt < attempts:
                    self._log("debug", f"Network hiccup; retrying ({attempt + 1}/{attempts})…")
                    self._sleep(1.2 * (attempt + 1))
                    continue
                raise ScrapeError(
                    f"Could not reach {domain}. Check the URL and your internet connection."
                ) from exc

            self._last_request_at = time.monotonic()
            status = response.status_code

            if status in allowed_status:
                return response

            if status == 429 and attempt < attempts:
                wait = self._retry_after_seconds(response, 1.5 * (attempt + 1))
                self._log(
                    "warn",
                    f"{domain} rate-limited a request (HTTP 429). Waiting {wait:.1f}s before retrying…",
                )
                self._sleep(max(wait, 1.0))
                continue

            if status in (500, 502, 504) and attempt < attempts:
                wait = 1.2 * (2**attempt)
                self._log("debug", f"Server error HTTP {status}; retrying in {wait:.1f}s…")
                self._sleep(wait)
                continue

            return response

        raise ScrapeError(f"Request to {domain} failed after retries.")  # pragma: no cover

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        allowed_status: set[int] | None = None,
    ) -> httpx.Response:
        response = self._request_raw(
            method,
            url,
            params=params,
            headers=headers,
            timeout=timeout,
            allow_status=allowed_status or set(),
        )
        status = response.status_code
        if 200 <= status < 400:
            return response

        domain = domain_from_url(str(response.url))
        detail = ""
        if status not in (401, 403, 429):
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = clean_text(body.get("message"))[:240]
            except Exception:
                detail = ""
        if status in (401, 403):
            error: ScrapeError = BlockedError(
                f"{domain} blocked the request (HTTP {status}). The site may have bot protection "
                "or the endpoint may be disabled. Try again with a slower crawl delay."
            )
        elif status == 429:
            error = RateLimitedError(
                f"{domain} rate-limited the request (HTTP 429) even after retries. "
                "Increase the crawl delay, wait a few minutes, or try again later."
            )
        elif status in (404, 410):
            error = NotFoundError(f"{domain} returned HTTP {status} for {path_and_query(url)}.")
        elif status >= 500:
            error = ScrapeError(
                f"{domain} returned a server error (HTTP {status}). Try again in a moment."
            )
        else:
            suffix = f": {detail}" if detail else "."
            error = ScrapeError(f"{domain} returned an unexpected response (HTTP {status}){suffix}")
        error.status_code = status
        error.detail = detail
        raise error

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        response = self.get(url, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            domain = domain_from_url(url)
            raise ScrapeError(
                f"{domain} did not return JSON from {path_and_query(url)}. "
                "The API may be disabled or protected by a bot challenge."
            ) from exc

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._client.close()
            except Exception:
                pass

    def __enter__(self) -> "HttpFetcher":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
