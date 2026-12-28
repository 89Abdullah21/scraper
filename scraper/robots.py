"""A small robots.txt parser with wildcard support (RFC 9309 style).

Python's stdlib RobotFileParser does not understand mid-path wildcards such as
``Disallow: /*?*``, which are very common on WordPress/WooCommerce sites. This
parser implements the usual longest-match rule with ``*`` and ``$`` support.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .common import dedupe_strings, path_and_query


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip()
    if not pattern.startswith(("/", "*")):
        pattern = "/" + pattern
    anchored_end = pattern.endswith("$")
    body = pattern[:-1] if anchored_end else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    regex = "^" + regex + ("$" if anchored_end else ".*")
    try:
        return re.compile(regex)
    except re.error:  # pragma: no cover - defensive
        return re.compile("^" + re.escape(body) + ".*")


class RobotsRules:
    """Parsed robots.txt rules for one crawler token."""

    def __init__(self, text: str = "", user_agent_token: str = "CartographBot") -> None:
        self.user_agent_token = (user_agent_token or "CartographBot").lower()
        self.sitemaps: list[str] = []
        self.crawl_delay: float | None = None
        self.rules: list[tuple[bool, str, re.Pattern[str]]] = []
        self._parse(text or "")

    def _parse(self, text: str) -> None:
        groups: list[dict] = []
        current: dict | None = None
        saw_rule = False
        sitemaps: list[str] = []

        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field, value = line.split(":", 1)
            field = field.strip().lower()
            value = value.strip()

            if field == "user-agent":
                if current is None or saw_rule:
                    current = {"agents": [], "rules": [], "crawl_delay": None}
                    groups.append(current)
                    saw_rule = False
                if value:
                    current["agents"].append(value.lower())
            elif field in ("allow", "disallow"):
                if current is None:
                    continue
                saw_rule = True
                if not value:
                    # An empty Disallow means "allow everything"; nothing to add.
                    continue
                current["rules"].append((field == "allow", value))
            elif field == "crawl-delay":
                if current is not None:
                    saw_rule = True
                    try:
                        delay = float(value)
                        if delay >= 0:
                            current["crawl_delay"] = delay
                    except ValueError:
                        pass
            elif field == "sitemap":
                if value:
                    sitemaps.append(value)

        self.sitemaps = dedupe_strings(sitemaps)

        token = self.user_agent_token
        specific = [
            g
            for g in groups
            if any(a != "*" and (a in token or token in a) for a in g["agents"])
        ]
        selected = specific if specific else [g for g in groups if "*" in g["agents"]]

        rules: list[tuple[bool, str, re.Pattern[str]]] = []
        delays: list[float] = []
        for group in selected:
            for allow, pattern in group["rules"]:
                rules.append((allow, pattern, _compile_pattern(pattern)))
            if group["crawl_delay"] is not None:
                delays.append(group["crawl_delay"])
        self.rules = rules
        if delays:
            self.crawl_delay = min(max(delays), 10.0)

    def is_allowed(self, url: str) -> bool:
        if not self.rules:
            return True
        path = path_and_query(url) or "/"
        parts = urlsplit(url)
        raw_path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        best_len = -1
        best_allow = False
        for allow, pattern, regex in self.rules:
            matched = regex.match(path) or regex.match(raw_path)
            if not matched:
                continue
            # Longest matching pattern wins; Allow wins on ties.
            length = len(pattern)
            if length > best_len or (length == best_len and allow and not best_allow):
                best_len = length
                best_allow = allow
        return True if best_len < 0 else best_allow


class RobotsUnavailable(RobotsRules):
    """Rules used when robots.txt cannot be retrieved — allow by default."""

    def __init__(self, user_agent_token: str = "CartographBot") -> None:
        super().__init__("", user_agent_token)
