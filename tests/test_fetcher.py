from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import NamedTuple

import pytest

from local_crawl_proxy.cache import SQLiteCache
from local_crawl_proxy.fetcher import CrawlFetcher, RobotsDenied
from local_crawl_proxy.policy import HostLimiter, PolicyError, URLPolicy, ValidatedURL
from local_crawl_proxy.robots import RobotsCache
from local_crawl_proxy.transport import FetchError, HTTPResponse, ResponseTooLarge

from .helpers import Clock, wait_for

SITE = "https://a.test/"
OTHER = "https://b.test/"
PAGE = HTTPResponse(200, {"Content-Type": "text/html"}, b"<p>hello world</p>")
POLICY = URLPolicy(resolver=lambda _: ["1.1.1.1"])


class Call(NamedTuple):
    target: ValidatedURL
    headers: Mapping[str, str]
    timeout: float
    max_bytes: int


class Script:
    def __init__(self, *responses: HTTPResponse | Exception) -> None:
        self.responses = iter(responses)
        self.calls: list[Call] = []

    def __call__(
        self,
        target: ValidatedURL,
        headers: Mapping[str, str],
        *,
        timeout: float,
        max_bytes: int,
    ) -> HTTPResponse:
        self.calls.append(Call(target, headers, timeout, max_bytes))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def test_policy_before_robots_before_cache() -> None:
    transport = Script(HTTPResponse(200, {}, b"User-agent: *\nDisallow: /"))
    with CrawlFetcher(transport=transport, policy=POLICY) as client:
        client.cache.put(SITE, 200, {}, b"cached")
        with pytest.raises(PolicyError):
            client.fetch("http://127.0.0.1/")
        assert not transport.calls
        with pytest.raises(RobotsDenied):
            client.fetch(SITE)
        assert [c.target.url for c in transport.calls] == [SITE + "robots.txt"]
        assert client.cache.stats()["hits"] == 0
        assert client.stats()["errors"] == 2


def test_robots_expiry_also_applies_to_cached_redirects() -> None:
    clock = Clock()
    transport = Script(HTTPResponse(302, {"Location": OTHER}, b""), PAGE)

    def rules(url: str) -> str:
        if url.startswith(OTHER) and clock.now >= 5:
            return "User-agent: *\nDisallow: /"
        return ""

    with CrawlFetcher(
        policy=POLICY, robots=RobotsCache(rules, clock=clock, ttl=5), transport=transport
    ) as client:
        assert client.fetch(SITE).body == PAGE.body
        assert client.fetch(SITE).cache_status == "HIT"
        clock.now = 5
        with pytest.raises(RobotsDenied):
            client.fetch(SITE)
        assert len(transport.calls) == 2


@pytest.mark.parametrize(
    ("code", "allowed"),
    [
        (200, True),
        (204, True),
        (401, False),
        (403, False),
        (404, True),
        (410, True),
        (429, False),
        (500, False),
    ],
)
def test_robots_http_status(code: int, allowed: bool) -> None:
    transport = Script(HTTPResponse(code, {}, b""), PAGE)
    with CrawlFetcher(
        policy=POLICY, transport=transport, limiter=HostLimiter(burst=2)
    ) as client:
        if allowed:
            assert client.fetch(SITE).body == PAGE.body
            assert len(transport.calls) == 2
        else:
            with pytest.raises((RobotsDenied, FetchError)):
                client.fetch(SITE)
            assert len(transport.calls) == 1


def test_transport_limits_headers_tracking_and_crawl_delay() -> None:
    clock = Clock()
    transport = Script(
        HTTPResponse(200, {}, b"User-agent: test-agent\nCrawl-delay: 2.5"), PAGE, PAGE
    )
    policy = URLPolicy(resolver=lambda _: ["1.1.1.1"], strip_tracking=True)
    with CrawlFetcher(
        transport=transport,
        policy=policy,
        limiter=HostLimiter(10, clock=clock, sleep=clock.sleep),
        user_agent="test-agent/1",
        max_bytes=1200,
        timeout=4,
    ) as client:
        first = client.fetch(SITE + "?utm_X=abc", max_chars=3)
        second = client.fetch(SITE)
        assert first.extraction.text == "hel" and first.extraction.truncated
        assert second.cache_status == "HIT" and second.extraction.text == "hello world"
        client.fetch(SITE + "next")
        assert clock.sleeps == [2.5, 2.5]
        assert transport.calls[1].timeout == 4 and transport.calls[1].max_bytes == 1200
        assert transport.calls[1].target.addresses == ("1.1.1.1",)
        assert transport.calls[1].headers["User-Agent"] == "test-agent/1"
        assert client.stats()["robots_requests"] == 1 and client.stats()["upstream"] == 2


def test_dns_rechecked_for_robots() -> None:
    answers = iter([["1.1.1.1"], ["10.0.0.1"]])
    transport = Script()
    with CrawlFetcher(
        policy=URLPolicy(resolver=lambda _: next(answers)), transport=transport
    ) as client:
        with pytest.raises(PolicyError):
            client.fetch(SITE)
        assert not transport.calls


def test_no_validator_leak_across_redirects() -> None:
    redirect = HTTPResponse(302, {"Location": OTHER}, b"")
    transport = Script(
        redirect,
        HTTPResponse(200, {"ETag": '"dest"'}, b"cached"),
        redirect,
        HTTPResponse(304, {}, b""),
    )
    with CrawlFetcher(
        policy=POLICY,
        transport=transport,
        ttl=0,
        robots=RobotsCache(lambda _: ""),
        limiter=HostLimiter(burst=8),
    ) as client:
        client.fetch(SITE)
        revalidated = client.fetch(SITE)
        assert revalidated.cache_status == "REVALIDATED" and revalidated.body == b"cached"
        assert "If-None-Match" not in transport.calls[2].headers
        assert transport.calls[3].headers["If-None-Match"] == '"dest"'
        assert client.stats()["revalidated"] == 1


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(200, {"Cache-Control": "no-store"}, b"x"),
        HTTPResponse(200, {"Cache-Control": "private, max-age=4"}, b"x"),
        HTTPResponse(200, {"Vary": "*"}, b"x"),
        HTTPResponse(404, {}, b"x"),
        HTTPResponse(503, {}, b"x"),
    ],
)
def test_do_not_store_uncacheable_responses(response: HTTPResponse) -> None:
    with CrawlFetcher(
        policy=POLICY, transport=Script(response), robots=RobotsCache(lambda _: "")
    ) as client:
        assert client.fetch(SITE).body == b"x"
        assert client.cache.peek(SITE) is None


@pytest.mark.parametrize(
    ("control", "age", "ttl"),
    [
        ("max-age=300", "0", 50),
        ('max-age="40"', "10", 30),
        ("no-cache", "0", 0),
        ("max-age=5", "10", 0),
        ("MAX-AGE=broken", "1", 0),
    ],
)
def test_server_can_shorten_ttl(control: str, age: str, ttl: int) -> None:
    transport = Script(HTTPResponse(200, {"Cache-Control": control, "Age": age}, b"page"))
    with (
        SQLiteCache(clock=Clock()) as cache,
        CrawlFetcher(
            cache,
            policy=POLICY,
            transport=transport,
            robots=RobotsCache(lambda _: ""),
            ttl=50,
        ) as client,
    ):
        assert client.fetch(SITE).entry.expires_at == ttl


@pytest.mark.parametrize(
    ("mime", "body", "expected"),
    [
        ("text/html; charset=iso-8859-1", b"<p>caf\xe9</p>", "café"),
        ("text/plain", b"literal <b>bold</b>", "literal <b>bold</b>"),
        ("application/json", b'{"x": 1}', '{"x": 1}'),
        ("text/html; charset=unknown", b"<span>ok</span>", "ok"),
        ("image/jpeg", b"\xff\xd8", ""),
    ],
)
def test_mime_and_decode(mime: str, body: bytes, expected: str) -> None:
    transport = Script(HTTPResponse(200, {"content-type": mime}, body))
    with CrawlFetcher(
        policy=POLICY, transport=transport, robots=RobotsCache(lambda _: "")
    ) as client:
        result = client.fetch(SITE)
        assert result.extraction.text == expected and result.body == body


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(304, {}, b""),
        HTTPResponse(302, {}, b""),
        HTTPResponse(200, {"Content-Encoding": "gzip"}, b"x"),
        TimeoutError("detail"),
    ],
)
def test_transport_failures(response: HTTPResponse | Exception) -> None:
    with CrawlFetcher(
        policy=POLICY, transport=Script(response), robots=RobotsCache(lambda _: "")
    ) as client:
        with pytest.raises(FetchError):
            client.fetch(SITE)
        assert client.cache.peek(SITE) is None and client.stats()["errors"] == 1


def test_byte_cap_applies_to_custom_transport_and_existing_cache() -> None:
    with CrawlFetcher(
        policy=POLICY, transport=Script(PAGE), robots=RobotsCache(lambda _: ""), max_bytes=5
    ) as client:
        with pytest.raises(ResponseTooLarge):
            client.fetch(SITE)
        client.cache.put(SITE, 200, {}, b"123456")
        with pytest.raises(ResponseTooLarge):
            client.fetch(SITE)


@pytest.mark.parametrize("error", [False, True])
def test_threaded_singleflight_shares_request_and_individual_budgets(error: bool) -> None:
    release = Event()
    calls: list[str] = []

    def reply(
        target: ValidatedURL, headers: Mapping[str, str], *, timeout: float, max_bytes: int
    ) -> HTTPResponse:
        calls.append(target.url)
        assert release.wait(5)
        if error:
            raise TimeoutError
        return PAGE

    with (
        CrawlFetcher(
            policy=POLICY, transport=reply, robots=RobotsCache(lambda _: "")
        ) as client,
        ThreadPoolExecutor(10) as pool,
    ):
        futures = [
            pool.submit(client.fetch, SITE + f"#fragment{n}", max_chars=n)
            for n in range(10)
        ]
        try:
            wait_for(lambda: client.stats()["coalesced"] == 9)
        finally:
            release.set()
        for n, future in enumerate(futures):
            if error:
                assert isinstance(future.exception(timeout=2), FetchError)
            else:
                assert (
                    future.result(timeout=2).extraction.text == "hello world"[:n].rstrip()
                )
        assert calls == [SITE]
        assert client.stats()["errors"] == (10 if error else 0)


def test_oversized_stale_cache_never_reused_via_304() -> None:
    def conditional(
        target: ValidatedURL, headers: Mapping[str, str], *, timeout: float, max_bytes: int
    ) -> HTTPResponse:
        if "If-None-Match" in headers:
            return HTTPResponse(304, {}, b"")
        return HTTPResponse(200, {}, b"tiny")

    with CrawlFetcher(
        policy=POLICY, transport=conditional, robots=RobotsCache(lambda _: ""), max_bytes=5
    ) as client:
        client.cache.put(SITE, 200, {"ETag": '"old"'}, b"long payload", ttl=0)
        result = client.fetch(SITE)
        assert result.body == b"tiny" and result.cache_status == "MISS"


@pytest.mark.parametrize("replacement", [True, False])
def test_prune_or_replace_during_revalidation_retries_without_conditions(
    replacement: bool,
) -> None:
    with SQLiteCache() as cache:
        cache.put(SITE, 200, {"ETag": '"a"'}, b"old", ttl=0)
        seen: list[Mapping[str, str]] = []

        def reply(
            target: ValidatedURL,
            headers: Mapping[str, str],
            *,
            timeout: float,
            max_bytes: int,
        ) -> HTTPResponse:
            seen.append(headers)
            if len(seen) == 1:
                if replacement:
                    cache.put(SITE, 200, {"ETag": '"b"'}, b"other")
                else:
                    assert cache.prune() == 1
                return HTTPResponse(304, {}, b"")
            return PAGE

        client = CrawlFetcher(
            cache,
            policy=POLICY,
            transport=reply,
            robots=RobotsCache(lambda _: ""),
            limiter=HostLimiter(burst=2),
        )
        result = client.fetch(SITE)
        assert result.cache_status == "MISS" and result.body == PAGE.body
        assert (
            len(seen) == 2 and "If-None-Match" in seen[0] and "If-None-Match" not in seen[1]
        )
        assert cache.peek(SITE) == result.entry


def test_revalidation_no_store_removes_stale_record() -> None:
    transport = Script(HTTPResponse(304, {"Cache-Control": "no-store"}, b""))
    with CrawlFetcher(
        policy=POLICY, transport=transport, robots=RobotsCache(lambda _: "")
    ) as client:
        client.cache.put(SITE, 200, {"ETag": '"a"'}, b"once", ttl=0)
        result = client.fetch(SITE)
        assert result.body == b"once" and result.cache_status == "REVALIDATED"
        assert not client.cache.peek(SITE) and client.cache.stats()["bytes_stored"] == 0


def test_declines_excessive_delay_without_sleeping() -> None:
    clock = Clock()
    with CrawlFetcher(
        policy=POLICY,
        transport=Script(HTTPResponse(200, {}, b"User-agent: *\nCrawl-delay: 999")),
        limiter=HostLimiter(clock=clock, sleep=clock.sleep),
    ) as client:
        with pytest.raises(RobotsDenied, match="delay"):
            client.fetch(SITE)
        assert not clock.sleeps and not client.stats()["upstream"]


def test_cached_redirect_limit_honors_new_fetcher_settings() -> None:
    with CrawlFetcher(
        policy=POLICY, robots=RobotsCache(lambda _: ""), transport=Script(), max_redirects=0
    ) as client:
        client.cache.put(SITE, 200, {}, b"cached", redirects=(OTHER,))
        with pytest.raises(FetchError, match="limit"):
            client.fetch(SITE)


def test_invalid_configuration_is_rejected_before_network_use() -> None:
    with pytest.raises(ValueError, match="transport"):
        CrawlFetcher(timeout=0)
    with pytest.raises(ValueError, match="TTL"):
        CrawlFetcher(ttl=-1)
    with pytest.raises(ValueError, match="agent"):
        CrawlFetcher(user_agent="bad\r\nHeader: injected")


def test_robot_redirect_gets_own_validation_and_shared_limiter() -> None:
    clock = Clock()
    transport = Script(
        HTTPResponse(302, {"location": OTHER + "rules"}, b""),
        HTTPResponse(200, {}, b"User-agent: *\nCrawl-delay: 1"),
        PAGE,
    )
    with CrawlFetcher(
        policy=POLICY,
        transport=transport,
        limiter=HostLimiter(5, clock=clock, sleep=clock.sleep),
    ) as client:
        result = client.fetch(SITE)
        assert result.cache_status == "MISS"
        assert [call.target.url for call in transport.calls] == [
            SITE + "robots.txt",
            OTHER + "rules",
            SITE,
        ]
        assert clock.sleeps == [1]
