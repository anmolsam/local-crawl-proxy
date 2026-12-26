"""Small robots.txt parser and a coalesced cache keyed by origin."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from urllib.parse import quote, urlsplit

from .coalesce import SingleFlight
from .policy import Clock

_ESCAPE = re.compile(r"%([a-fA-F0-9]{2})")


def _path_octets(value: str) -> str:
    def normalize(match: re.Match[str]) -> str:
        char = chr(int(match[1], 16))
        if char.isascii() and (char.isalnum() or char in "-._~"):
            return char
        return match[0].upper()

    return _ESCAPE.sub(normalize, quote(value, safe="/:@!$&'()*+,;=-._~%?"))


@dataclass(frozen=True)
class _Rule:
    pattern: str
    allow: bool

    @property
    def length(self) -> int:
        return len(self.pattern.removesuffix("$").replace("*", ""))

    def matches(self, target: str) -> bool:
        # Search literals in order without handing untrusted globs to a regex.
        anchored = self.pattern.endswith("$")
        parts = self.pattern.removesuffix("$").split("*")
        if not target.startswith(parts[0]):
            return False
        if len(parts) == 1:
            return not anchored or target == parts[0]
        offset = len(parts[0])
        for part in parts[1:-1]:
            position = target.find(part, offset)
            if position < 0:
                return False
            offset = position + len(part)
        if anchored:
            return target.endswith(parts[-1], offset)
        return target.find(parts[-1], offset) >= 0


@dataclass(frozen=True)
class RobotsRules:
    """The merged rules for one user agent."""

    rules: tuple[_Rule, ...] = ()
    crawl_delay: float = 0.0

    @classmethod
    def parse(cls, text: str, user_agent: str = "local-crawl-proxy") -> RobotsRules:
        agent = user_agent.lower()
        best = -1
        selected: list[_Rule] = []
        delay = 0.0
        specificity = -1
        in_rules = False
        for raw in text.lstrip("\ufeff").splitlines():
            key, separator, value = raw.partition("#")[0].partition(":")
            if not separator:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if in_rules:
                    specificity = -1
                    in_rules = False
                name = value.lower()
                if name == "*":
                    specificity = max(specificity, 0)
                elif name and name in agent:
                    specificity = max(specificity, len(name))
                continue
            if key not in ("allow", "disallow", "crawl-delay"):
                continue
            in_rules = True
            if specificity < 0 or specificity < best:
                continue
            if specificity > best:
                best = specificity
                selected.clear()
                delay = 0.0
            if not value:
                continue
            if key == "crawl-delay":
                try:
                    seconds = float(value)
                except ValueError:
                    continue
                if math.isfinite(seconds) and seconds >= 0:
                    delay = max(delay, seconds)
            else:
                selected.append(_Rule(_path_octets(value), key == "allow"))
        return cls(tuple(selected), delay)

    def allowed(self, url: str) -> bool:
        if url.startswith("/"):
            path = url.partition("#")[0]
        else:
            parsed = urlsplit(url)
            path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        target = _path_octets(path)
        return max(
            ((rule.length, rule.allow) for rule in self.rules if rule.matches(target)),
            default=(-1, True),
        )[1]


class RobotsCache:
    """Fetch robots.txt once per scheme, host and port within the TTL."""

    def __init__(
        self,
        loader: Callable[[str], str],
        user_agent: str = "local-crawl-proxy",
        *,
        ttl: float = 3600.0,
        clock: Clock = time.monotonic,
    ) -> None:
        if not math.isfinite(ttl) or ttl < 0:
            raise ValueError("invalid robots TTL")
        self._loader = loader
        self._agent = user_agent
        self._ttl = ttl
        self._clock = clock
        self._lock = Lock()
        self._entries: dict[str, tuple[float, RobotsRules]] = {}
        self._flight: SingleFlight[RobotsRules] = SingleFlight()

    def rules_for(self, url: str) -> RobotsRules:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc.lower()}"

        def load() -> RobotsRules:
            with self._lock:
                cached = self._entries.get(origin)
                if cached and self._clock() < cached[0]:
                    return cached[1]
            rules = RobotsRules.parse(self._loader(origin + "/robots.txt"), self._agent)
            with self._lock:
                self._entries[origin] = self._clock() + self._ttl, rules
            return rules

        return self._flight.do(origin, load)
