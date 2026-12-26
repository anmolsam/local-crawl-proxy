"""URL identity, address validation and per-host request scheduling."""

from __future__ import annotations

import ipaddress
import math
import re
import socket
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

Resolver = Callable[[str], Iterable[str]]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NUMERIC = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*")
_DOT = re.compile(r"%2e", re.I)


class PolicyError(ValueError):
    """The URL or one of its possible destinations violates the policy."""


def _host(name: str) -> str:
    if not name or "%" in name:
        raise PolicyError("invalid host")
    try:
        host = name.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError as exc:
        raise PolicyError("invalid internationalized host") from exc
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        if (
            len(host) > 253
            or _NUMERIC.fullmatch(host)
            or not all(_LABEL.fullmatch(label) for label in host.split("."))
        ):
            raise PolicyError("invalid or ambiguous host") from None
    return host


def _path(value: str) -> str:
    # Treat percent-encoded dots as dots before comparing paths with robots rules.
    parts: list[str] = []
    for segment in (value or "/").split("/")[1:]:
        dot = _DOT.sub(".", segment)
        if dot == "..":
            if parts:
                parts.pop()
        elif dot != ".":
            parts.append(segment)
    if value and _DOT.sub(".", value.rsplit("/", 1)[-1]) in (".", ".."):
        parts.append("")
    return quote("/" + "/".join(parts), safe="/:@!$&'()*+,;=-._~%")


def canonicalize_url(url: str, *, strip_tracking: bool = False) -> str:
    """Normalize an absolute HTTP URL without doing any network I/O."""
    if not url or re.search(r"[\x00-\x1f\x7f\\]", url) or url != url.strip():
        raise PolicyError("invalid URL characters")
    try:
        parsed = urlsplit(url)
        port = parsed.port
        name = parsed.hostname
    except ValueError as exc:
        raise PolicyError("malformed URL or port") from exc
    if parsed.scheme not in ("http", "https") or not name:
        raise PolicyError("absolute HTTP or HTTPS URL required")
    if "@" in parsed.netloc:
        raise PolicyError("URL credentials are prohibited")
    if port == 0 or parsed.netloc.endswith(":"):
        raise PolicyError("invalid port")
    host = _host(name)
    authority = f"[{host}]" if ":" in host else host
    # Reject bracket suffixes and other authorities parsed differently by clients.
    if "[" in parsed.netloc and not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", parsed.netloc):
        raise PolicyError("invalid bracketed host")
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        authority += f":{port}"
    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True, errors="strict")
        if strip_tracking:
            pairs = [
                (key, val)
                for key, val in pairs
                if not key.lower().startswith("utm_")
                and key.lower() not in ("fbclid", "gclid")
            ]
        query = urlencode(sorted(pairs))
        return urlunsplit((parsed.scheme, authority, _path(parsed.path), query, ""))
    except UnicodeError as exc:
        raise PolicyError("invalid URL encoding") from exc


def resolve_host(host: str) -> Iterable[str]:
    return [
        str(record[4][0])
        for record in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ]


def _matches(host: str, domains: frozenset[str]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _permitted_ip(address: str, allow_loopback: bool) -> bool:
    if "%" in address:
        return False
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _permitted_ip(str(ip.ipv4_mapped), allow_loopback)
        if ip.is_site_local or ip.sixtofour is not None or ip.teredo is not None:
            return False
    elif ip in ipaddress.IPv4Network("192.0.0.0/24"):
        return False
    if ip.is_loopback:
        return allow_loopback
    return ip.is_global and not (ip.is_reserved or ip.is_multicast or ip.is_link_local)


@dataclass(frozen=True)
class ValidatedURL:
    url: str
    host: str
    addresses: tuple[str, ...]


class URLPolicy:
    """Require every DNS answer to be safe, even on an allowed domain."""

    def __init__(
        self,
        *,
        allowlist: Iterable[str] = (),
        denylist: Iterable[str] = (),
        allow_loopback: bool = False,
        strip_tracking: bool = False,
        resolver: Resolver = resolve_host,
    ) -> None:
        self.allowlist = frozenset(_host(name) for name in allowlist)
        self.denylist = frozenset(_host(name) for name in denylist)
        self.allow_loopback = allow_loopback
        self.strip_tracking = strip_tracking
        self.resolver = resolver

    def validate(self, url: str) -> ValidatedURL:
        normalized = canonicalize_url(url, strip_tracking=self.strip_tracking)
        host = urlsplit(normalized).hostname
        assert host is not None
        if _matches(host, self.denylist) or (
            self.allowlist and not _matches(host, self.allowlist)
        ):
            raise PolicyError("domain blocked by policy")
        if not self.allow_loopback and (host == "localhost" or host.endswith(".localhost")):
            raise PolicyError("loopback host blocked")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            try:
                addresses = tuple(dict.fromkeys(self.resolver(host)))
            except (OSError, UnicodeError) as exc:
                raise PolicyError("DNS lookup failed") from exc
        else:
            addresses = (str(literal),)
        try:
            allowed = bool(addresses) and all(
                _permitted_ip(address, self.allow_loopback) for address in addresses
            )
        except ValueError as exc:
            raise PolicyError("invalid DNS answer") from exc
        if not allowed:
            raise PolicyError("non-public or missing destination address")
        return ValidatedURL(normalized, host, addresses)


class TokenBucket:
    """A thread-safe bucket. The rate is measured in tokens per second."""

    def __init__(
        self,
        rate: float,
        capacity: int = 1,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
    ) -> None:
        if not math.isfinite(rate) or rate <= 0 or capacity < 1:
            raise ValueError("rate and capacity must be positive")
        self._rate = rate
        self._capacity = capacity
        self._tokens = float(capacity)
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._last_start: float | None = None
        self._next_start = self._updated
        self._lock = Lock()

    def _take(self, delay: float) -> float:
        with self._lock:
            now = self._clock()
            self._tokens = min(
                self._capacity, self._tokens + (now - self._updated) * self._rate
            )
            self._updated = now
            wait = max((1 - self._tokens) / self._rate, self._next_start - now)
            if self._last_start is not None:
                wait = max(wait, self._last_start + delay - now)
            if wait > max(1e-12, math.ulp(now)):
                return wait
            self._tokens = max(0.0, self._tokens - 1)
            self._last_start = now
            self._next_start = now + delay
            return 0.0

    def try_acquire(self) -> bool:
        return self._take(0.0) == 0

    def acquire(self, crawl_delay: float = 0.0) -> None:
        if not math.isfinite(crawl_delay) or crawl_delay < 0:
            raise ValueError("invalid crawl delay")
        while wait := self._take(crawl_delay):
            self._sleep(wait)


class HostLimiter:
    """Limit active requests and start times independently for each host."""

    def __init__(
        self,
        rate: float = 1.0,
        burst: int = 1,
        concurrency: int = 2,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
    ) -> None:
        if not math.isfinite(rate) or rate <= 0 or burst < 1 or concurrency < 1:
            raise ValueError("rate, burst and concurrency must be positive")
        self._rate, self._burst, self._concurrency = rate, burst, concurrency
        self._clock, self._sleep = clock, sleep
        self._lock = Lock()
        self._hosts: dict[str, tuple[TokenBucket, BoundedSemaphore]] = {}

    @contextmanager
    def limit(self, host: str, crawl_delay: float = 0.0) -> Iterator[None]:
        key = host.lower()
        with self._lock:
            if key not in self._hosts:
                bucket = TokenBucket(
                    self._rate, self._burst, clock=self._clock, sleep=self._sleep
                )
                self._hosts[key] = bucket, BoundedSemaphore(self._concurrency)
            bucket, slots = self._hosts[key]
        with slots:
            bucket.acquire(crawl_delay)
            yield
