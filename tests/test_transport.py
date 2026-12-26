from __future__ import annotations

from collections.abc import Iterator

import pytest

from local_crawl_proxy.fetcher import CrawlFetcher, RobotsDenied
from local_crawl_proxy.policy import HostLimiter, PolicyError, URLPolicy
from local_crawl_proxy.transport import FetchError, HTTPResponse, ResponseTooLarge

from .origin import Origin, RequestRecord

HTML = HTTPResponse(200, {"Content-Type": "text/html"}, b"<h1>hello</h1>")


@pytest.fixture
def local_fetcher() -> Iterator[CrawlFetcher]:
    with CrawlFetcher(
        policy=URLPolicy(allow_loopback=True), limiter=HostLimiter(burst=50)
    ) as client:
        yield client


def test_real_get_pinned_host_and_no_environment_proxy(
    origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://forbidden.test:4321/")
    monkeypatch.setenv("no_proxy", "")
    origin.routes["/page?a=1&b=2"] = HTML
    lookups: list[str] = []

    def resolve(host: str) -> list[str]:
        lookups.append(host)
        return ["127.0.0.1"]

    policy = URLPolicy(allow_loopback=True, resolver=resolve)
    with CrawlFetcher(policy=policy, limiter=HostLimiter(burst=10)) as client:
        url = f"http://origin.test:{origin.server_port}/page?b=2&a=1#frag"
        result = client.fetch(url)
        assert result.entry.url == f"http://origin.test:{origin.server_port}/page?a=1&b=2"
        assert result.cache_status == "MISS" and result.status == 200
        assert result.body == HTML.body and result.extraction.markdown == "# hello"
        assert client.fetch(url).cache_status == "HIT"
        assert lookups == ["origin.test"] * 3
        assert origin.paths == ["/robots.txt", "/page?a=1&b=2"]
        assert all(
            r.headers["host"] == f"origin.test:{origin.server_port}"
            for r in origin.requests
        )
        assert origin.requests[1].headers["accept-encoding"] == "identity"
        assert "proxy-authorization" not in origin.requests[1].headers


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirects_relative_location(
    origin: Origin, local_fetcher: CrawlFetcher, code: int
) -> None:
    origin.routes["/go"] = HTTPResponse(code, {"Location": "dir/page#topic"}, b"")
    origin.routes["/dir/page"] = HTTPResponse(
        200, {"Content-Type": "text/html"}, b'<a href="child">link</a>'
    )
    result = local_fetcher.fetch(origin.url + "/go")
    assert result.entry.final_url == origin.url + "/dir/page"
    assert result.extraction.links[0].url == origin.url + "/dir/child"
    assert local_fetcher.fetch(origin.url + "/go").cache_status == "HIT"
    assert origin.paths == ["/robots.txt", "/go", "/dir/page"]


@pytest.mark.parametrize(
    "target",
    [
        "http://10.2.3.4/",
        "http://169.254.169.254/",
        "//[fc00::1]/",
        "file:///etc/hosts",
        "ftp://example.org/",
        "http://user@127.0.0.1",
    ],
)
def test_block_unsafe_second_redirect(
    origin: Origin, local_fetcher: CrawlFetcher, target: str
) -> None:
    origin.routes["/a"] = HTTPResponse(302, {"Location": "/b"}, b"")
    origin.routes["/b"] = HTTPResponse(307, {"Location": target}, b"")
    with pytest.raises(PolicyError):
        local_fetcher.fetch(origin.url + "/a")
    assert origin.paths == ["/robots.txt", "/a", "/b"]
    assert local_fetcher.cache.stats()["entries"] == 0


def test_robots_redirect_checked_before_dial(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    origin.routes["/robots.txt"] = HTTPResponse(
        302, {"Location": "http://192.168.1.1/rules"}, b""
    )
    with pytest.raises(PolicyError):
        local_fetcher.fetch(origin.url + "/a")
    assert origin.paths == ["/robots.txt"]


def test_robots_enforced_on_redirected_path(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    origin.routes["/robots.txt"] = HTTPResponse(
        200, {}, b"User-agent: *\nDisallow: /private"
    )
    origin.routes["/a"] = HTTPResponse(302, {"Location": "/private"}, b"")
    with pytest.raises(RobotsDenied):
        local_fetcher.fetch(origin.url + "/a")
    assert origin.paths == ["/robots.txt", "/a"]


def test_redirect_loop(origin: Origin, local_fetcher: CrawlFetcher) -> None:
    origin.routes["/a"] = HTTPResponse(301, {"Location": "/a#again"}, b"")
    with pytest.raises(FetchError, match="loop"):
        local_fetcher.fetch(origin.url + "/a")
    assert origin.paths == ["/robots.txt", "/a"]


def test_redirect_limit(origin: Origin) -> None:
    origin.routes["/a"] = HTTPResponse(301, {"Location": "/b"}, b"")
    origin.routes["/b"] = HTTPResponse(302, {"Location": "/c"}, b"")
    with (
        CrawlFetcher(
            max_redirects=1,
            policy=URLPolicy(allow_loopback=True),
            limiter=HostLimiter(burst=10),
        ) as client,
        pytest.raises(FetchError, match="limit"),
    ):
        client.fetch(origin.url + "/a")
    assert origin.paths == ["/robots.txt", "/a", "/b"]


@pytest.mark.parametrize("length", [None, "9"])
def test_limit_with_and_without_content_length(origin: Origin, length: str | None) -> None:
    origin.routes["/doc"] = HTTPResponse(
        200, {} if length is None else {"Content-Length": length}, b"123456789"
    )
    with CrawlFetcher(
        max_bytes=8, policy=URLPolicy(allow_loopback=True), limiter=HostLimiter(burst=10)
    ) as client:
        with pytest.raises(ResponseTooLarge):
            client.fetch(origin.url + "/doc")
        assert client.cache.stats()["entries"] == 0


def test_truncated_upstream_body_is_not_cached(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    origin.routes["/short"] = HTTPResponse(200, {"Content-Length": "20"}, b"oops")
    with pytest.raises(FetchError, match="incomplete"):
        local_fetcher.fetch(origin.url + "/short")
    assert local_fetcher.cache.stats()["entries"] == 0


def test_real_304_validators_and_empty_body(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    def reply(record: RequestRecord) -> HTTPResponse:
        if "if-none-match" in record.headers:
            return HTTPResponse(304, {"Cache-Control": "max-age=60"}, b"")
        return HTTPResponse(
            200,
            {"ETag": '"one"', "Last-Modified": "yesterday", "Cache-Control": "no-cache"},
            b"hello",
        )

    origin.routes["/page"] = reply
    first = local_fetcher.fetch(origin.url + "/page")
    second = local_fetcher.fetch(origin.url + "/page")
    assert first.cache_status == "MISS" and second.cache_status == "REVALIDATED"
    assert second.body == b"hello" and second.status == 200
    assert origin.requests[-1].headers["if-none-match"] == '"one"'
    assert origin.requests[-1].headers["if-modified-since"] == "yesterday"
    assert local_fetcher.fetch(origin.url + "/page").cache_status == "HIT"
    assert origin.paths == ["/robots.txt", "/page", "/page"]


def test_repeated_cache_control_honors_no_store(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    origin.routes["/doc"] = HTTPResponse(
        200, {"Cache-Control": "no-store", "cache-control": "max-age=300"}, b"private"
    )
    url = origin.url + "/doc"
    assert local_fetcher.fetch(url).body == b"private"
    assert local_fetcher.cache.peek(url) is None


def test_ambiguous_redirect_is_rejected(
    origin: Origin, local_fetcher: CrawlFetcher
) -> None:
    origin.routes["/doc"] = HTTPResponse(
        302, {"location": "/first", "Location": "/other"}, b""
    )
    with pytest.raises(FetchError, match="ambiguous"):
        local_fetcher.fetch(origin.url + "/doc")
    assert origin.paths == ["/robots.txt", "/doc"]
