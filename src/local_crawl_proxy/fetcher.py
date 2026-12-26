"""Coordinate policy, robots, caching and one-hop HTTP transport."""

from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from http.client import HTTPException
from threading import Lock
from types import TracebackType
from typing import Literal
from urllib.parse import urljoin

from . import __version__
from .cache import CacheEntry, SQLiteCache
from .coalesce import SingleFlight
from .extract import Extraction, extract_html, extract_text
from .policy import Clock, HostLimiter, PolicyError, URLPolicy, ValidatedURL
from .robots import RobotsCache
from .transport import (
    REDIRECTS,
    FetchError,
    HTTPResponse,
    ResponseTooLarge,
    Transport,
    response_headers,
    urllib_transport,
)

CacheStatus = Literal["HIT", "MISS", "REVALIDATED"]
DEFAULT_AGENT = f"local-crawl-proxy/{__version__}"


class RobotsDenied(PolicyError):
    """The site's robots rules prohibit this request."""


@dataclass(frozen=True)
class FetchResult:
    entry: CacheEntry
    cache_status: CacheStatus
    extraction: Extraction

    @property
    def body(self) -> bytes:
        return self.entry.body

    @property
    def status(self) -> int:
        return self.entry.status

    def as_dict(self) -> dict[str, object]:
        return {
            **self.entry.metadata(),
            "cache": self.cache_status,
            **self.extraction.as_dict(),
        }


def extract_entry(entry: CacheEntry) -> Extraction:
    info = Message()
    info["Content-Type"] = entry.content_type
    mime = info.get_content_type()
    charset = info.get_content_charset() or "utf-8-sig"
    try:
        source = entry.body.decode(charset, "replace")
    except (LookupError, UnicodeError, ValueError):
        source = entry.body.decode("utf-8-sig", "replace")
    if mime in ("text/html", "application/xhtml+xml") or (
        "content-type" not in entry.headers and source.lstrip().startswith("<")
    ):
        return extract_html(source, base_url=entry.final_url)
    if (
        mime.startswith("text/")
        or mime.endswith(("json", "xml"))
        or "content-type" not in entry.headers
    ):
        return extract_text(source)
    return extract_text("")


def _storage(headers: Mapping[str, str], ttl: float) -> tuple[bool, float]:
    directives: dict[str, str] = {}
    for item in headers.get("cache-control", "").lower().split(","):
        name, _, value = item.partition("=")
        directives[name.strip()] = value.strip(' "')
    if (
        "private" in directives
        or "no-store" in directives
        or "*" in (name.strip() for name in headers.get("vary", "").split(","))
    ):
        return False, 0
    if "no-cache" in directives:
        return True, 0
    if "max-age" in directives:
        try:
            age = max(0, int(headers.get("age", "0")))
            ttl = min(ttl, max(0, int(directives["max-age"]) - age))
        except ValueError:
            ttl = 0
    return True, ttl


class CrawlFetcher:
    """A shared, thread-safe GET client. Callers own any supplied cache."""

    def __init__(
        self,
        cache: SQLiteCache | None = None,
        *,
        policy: URLPolicy | None = None,
        robots: RobotsCache | None = None,
        robots_ttl: float = 3600,
        limiter: HostLimiter | None = None,
        transport: Transport = urllib_transport,
        user_agent: str = DEFAULT_AGENT,
        ttl: float = 300,
        timeout: float = 10,
        max_bytes: int = 5 * 1024 * 1024,
        max_redirects: int = 5,
        clock: Clock = time.monotonic,
    ) -> None:
        if timeout <= 0 or not math.isfinite(timeout) or max_bytes < 1 or max_redirects < 0:
            raise ValueError("invalid transport limits")
        if not math.isfinite(ttl) or ttl < 0:
            raise ValueError("invalid cache TTL")
        if (
            not user_agent.strip()
            or not user_agent.isascii()
            or not user_agent.isprintable()
        ):
            raise ValueError("invalid user agent")
        self.policy = policy or URLPolicy()
        self.limiter = limiter or HostLimiter()
        self.transport = transport
        self.user_agent = user_agent
        self.ttl = ttl
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.robots = robots or RobotsCache(
            self._load_robots, user_agent, ttl=robots_ttl, clock=clock
        )
        self._owns_cache = cache is None
        self.cache = cache if cache is not None else SQLiteCache()
        self._flight: SingleFlight[tuple[CacheEntry, CacheStatus]] = SingleFlight()
        self._lock = Lock()
        self._metrics: Counter[str] = Counter(
            requests=0, upstream=0, robots_requests=0, redirects=0, errors=0, revalidated=0
        )

    def __enter__(self) -> CrawlFetcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_cache:
            self.cache.close()

    def _count(self, name: str) -> None:
        with self._lock:
            self._metrics[name] += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {**self._metrics, "coalesced": self._flight.joined}

    def _load_robots(self, url: str) -> str:
        response, _ = self._walk(self.policy.validate(url), robots=True)
        if response.status in (404, 410):
            return ""
        if response.status in (401, 403):
            return "User-agent: *\nDisallow: /"
        if not 200 <= response.status < 300:
            raise FetchError("robots.txt unavailable")
        return response.body.decode("utf-8-sig", "replace")

    def _delay(self, target: ValidatedURL) -> float:
        rules = self.robots.rules_for(target.url)
        if not rules.allowed(target.url):
            raise RobotsDenied("disallowed by robots.txt")
        if rules.crawl_delay > 60:
            raise RobotsDenied("crawl delay exceeds 60 seconds")
        return rules.crawl_delay

    def _request(
        self, target: ValidatedURL, headers: Mapping[str, str], delay: float, robots: bool
    ) -> HTTPResponse:
        limit = 512 * 1024 if robots else self.max_bytes
        with self.limiter.limit(target.host, delay):
            self._count("robots_requests" if robots else "upstream")
            try:
                response = self.transport(
                    target, headers, timeout=self.timeout, max_bytes=limit
                )
            except (OSError, HTTPException) as exc:
                raise FetchError("upstream request failed") from exc
            if len(response.body) > limit:
                raise ResponseTooLarge("response exceeds byte limit")
            fields = response_headers(response.headers.items())
            if fields.get("content-encoding", "identity").lower() not in ("", "identity"):
                raise FetchError("unexpected content encoding")
            return HTTPResponse(response.status, fields, response.body)

    def _walk(
        self,
        target: ValidatedURL,
        *,
        delay: float = 0,
        stale: CacheEntry | None = None,
        robots: bool = False,
    ) -> tuple[HTTPResponse, tuple[str, ...]]:
        chain: list[str] = []
        seen = {target.url}
        while True:
            headers = {
                "User-Agent": self.user_agent,
                "Accept-Encoding": "identity",
                "Accept": "*/*",
            }
            validators = (
                stale.conditional_headers()
                if stale and stale.final_url == target.url
                else {}
            )
            response = self._request(target, {**headers, **validators}, delay, robots)
            if response.status == 304 and not validators:
                raise FetchError("unexpected 304 response")
            if response.status not in REDIRECTS:
                return response, tuple(chain)
            location = response.headers.get("location")
            if not location:
                raise FetchError("redirect missing location")
            if len(chain) >= self.max_redirects:
                raise FetchError("redirect limit exceeded")
            try:
                destination = urljoin(target.url, location)
            except ValueError as exc:
                raise PolicyError("invalid redirect destination") from exc
            target = self.policy.validate(destination)
            if target.url in seen:
                raise FetchError("redirect loop")
            seen.add(target.url)
            chain.append(target.url)
            self._count("redirects")
            if not robots:
                delay = self._delay(target)

    def _hit(self, entry: CacheEntry) -> tuple[CacheEntry, CacheStatus]:
        if len(entry.body) > self.max_bytes:
            raise ResponseTooLarge("cached response exceeds byte limit")
        if len(entry.redirects) > self.max_redirects:
            raise FetchError("cached redirect limit exceeded")
        for url in entry.redirects:
            self._delay(self.policy.validate(url))
        return entry, "HIT"

    def _fill(self, target: ValidatedURL, delay: float) -> tuple[CacheEntry, CacheStatus]:
        # A prior producer may have completed after our first lookup but before do().
        stale = self.cache.peek(target.url)
        if stale and stale.is_fresh(self.cache.clock()):
            return self._hit(stale)
        if stale and len(stale.body) > self.max_bytes:
            stale = None
        response, chain = self._walk(target, delay=delay, stale=stale)
        if response.status == 304 and stale:
            store, ttl = _storage({**stale.headers, **response.headers}, self.ttl)
            refreshed = self.cache.refresh(
                target.url,
                ttl=ttl,
                headers=response.headers,
                redirects=chain,
                expected=stale,
                store=store,
            )
            if refreshed is not None:
                self._count("revalidated")
                return refreshed, "REVALIDATED"
            # Pruned or replaced during the request. Retry once without validators.
            response, chain = self._walk(target, delay=delay)
        store, ttl = _storage(response.headers, self.ttl)
        entry = self.cache.put(
            target.url,
            response.status,
            response.headers,
            response.body,
            ttl=ttl,
            redirects=chain,
            store=store and response.status == 200,
        )
        return entry, "MISS"

    def fetch(
        self,
        url: str,
        *,
        max_words: int | None = None,
        max_chars: int | None = None,
        max_tokens: int | None = None,
    ) -> FetchResult:
        if any(n is not None and n < 0 for n in (max_words, max_chars, max_tokens)):
            raise ValueError("budgets must be non-negative")
        self._count("requests")
        try:
            target = self.policy.validate(url)
            delay = self._delay(target)
            cached = self.cache.get(target.url)
            if cached and cached.is_fresh(self.cache.clock()):
                entry, status = self._hit(cached)
            else:
                entry, status = self._flight.do(
                    target.url, lambda: self._fill(target, delay)
                )
            extraction = extract_entry(entry).limited(max_words, max_chars, max_tokens)
            return FetchResult(entry, status, extraction)
        except Exception:
            self._count("errors")
            raise
