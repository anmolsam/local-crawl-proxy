from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from http.client import HTTPConnection
from threading import Thread
from typing import NamedTuple
from urllib.parse import urlencode

import pytest

from local_crawl_proxy.fetcher import CrawlFetcher
from local_crawl_proxy.policy import HostLimiter, URLPolicy
from local_crawl_proxy.server import CrawlHTTPServer
from local_crawl_proxy.transport import HTTPResponse

from .origin import Origin, RequestRecord

BODY = b"<title>Doc</title><h1>Hello</h1><p>world</p>"


class Reply(NamedTuple):
    code: int
    headers: dict[str, str]
    body: bytes


def request(
    proxy: CrawlHTTPServer,
    path: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> Reply:
    with closing(HTTPConnection("127.0.0.1", proxy.server_port, timeout=4)) as client:
        client.request(method, path, headers=headers or {})
        reply = client.getresponse()
        return Reply(
            reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read()
        )


def path_for(url: str, **options: str) -> str:
    return "/fetch?" + urlencode({"url": url, **options})


@pytest.fixture
def proxy() -> Iterator[CrawlHTTPServer]:
    with (
        CrawlFetcher(
            policy=URLPolicy(allow_loopback=True),
            limiter=HostLimiter(burst=40),
            max_bytes=1024,
        ) as fetcher,
        CrawlHTTPServer(fetcher, port=0) as server,
    ):
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)
            assert not thread.is_alive()


def test_local_health_and_empty_stats(proxy: CrawlHTTPServer) -> None:
    assert proxy.server_address[0] == "127.0.0.1"
    health = request(proxy, "/health")
    assert health.code == 200 and json.loads(health.body) == {"status": "ok"}
    stats = json.loads(request(proxy, "/stats").body)
    assert stats["cache"]["entries"] == 0 and stats["fetcher"]["requests"] == 0


@pytest.mark.parametrize(
    ("fmt", "content"),
    [
        ("markdown", "text/markdown"),
        ("text", "text/plain"),
        ("raw", "application/octet-stream"),
        ("json", "application/json"),
    ],
)
def test_proxy_fetch_formats_and_hit(
    proxy: CrawlHTTPServer, origin: Origin, fmt: str, content: str
) -> None:
    origin.routes["/doc?a=1&b=2"] = HTTPResponse(200, {"Content-Type": "text/html"}, BODY)
    path = path_for(origin.url + "/doc?b=2&a=1", format=fmt)
    first = request(proxy, path)
    second = request(proxy, path)
    assert first.code == second.code == 200
    assert first.headers["x-cache"] == "MISS" and second.headers["x-cache"] == "HIT"
    assert first.headers["content-type"].startswith(content)
    assert int(first.headers["content-length"]) == len(first.body)
    assert first.headers["x-content-type-options"] == "nosniff"
    assert origin.paths == ["/robots.txt", "/doc?a=1&b=2"]
    if fmt == "json":
        data = json.loads(second.body)
        assert data["title"] == "Doc" and data["cache"] == "HIT"
        assert data["text"] == "Hello\n\nworld" and data["markdown"] == "# Hello\n\nworld"
    elif fmt == "raw":
        assert second.body == BODY and first.headers["content-disposition"] == "attachment"
    elif fmt == "text":
        assert second.body == b"Hello\n\nworld"
    else:
        assert second.body == b"# Hello\n\nworld"
    stats = json.loads(request(proxy, "/stats").body)
    assert stats["cache"]["hits"] == stats["cache"]["misses"] == 1
    assert stats["fetcher"]["upstream"] == 1 and stats["fetcher"]["requests"] == 2


def test_proxy_revalidation_header(proxy: CrawlHTTPServer, origin: Origin) -> None:
    def conditional(record: RequestRecord) -> HTTPResponse:
        if record.headers.get("if-none-match") == '"entry"':
            return HTTPResponse(304, {"Cache-Control": "max-age=60"}, b"")
        return HTTPResponse(
            200, {"ETag": '"entry"', "Cache-Control": "max-age=0"}, b"original"
        )

    origin.routes["/doc"] = conditional
    path = path_for(origin.url + "/doc")
    assert request(proxy, path).headers["x-cache"] == "MISS"
    updated = request(proxy, path)
    assert updated.code == 200 and updated.body == b"original"
    assert updated.headers["x-cache"] == "REVALIDATED"
    assert request(proxy, path).headers["x-cache"] == "HIT"


def test_proxy_budgets_independent_of_caching(
    proxy: CrawlHTTPServer, origin: Origin
) -> None:
    origin.routes["/"] = HTTPResponse(200, {"Content-Type": "text/html"}, BODY)
    limited = request(proxy, path_for(origin.url, format="json", max_chars="3"))
    assert json.loads(limited.body)["truncated"] is True
    assert json.loads(limited.body)["text"] == "Hel"
    assert request(proxy, path_for(origin.url)).body == b"# Hello\n\nworld"


def test_proxy_prune_is_post_only(proxy: CrawlHTTPServer) -> None:
    proxy.fetcher.cache.put("http://a.test/", 200, {}, b"x", ttl=0)
    assert request(proxy, "/cache/prune").code == 405
    assert proxy.fetcher.cache.stats()["entries"] == 1
    result = request(proxy, "/cache/prune", "POST")
    assert result.code == 200 and json.loads(result.body) == {"pruned": 1}
    assert proxy.fetcher.cache.stats()["entries"] == 0


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/missing", 404),
        ("/fetch", 400),
        ("/fetch?url=", 400),
        ("/fetch?url=a&url=b", 400),
        ("/fetch?url=test&format=csv", 400),
        ("/fetch?url=x&bad=true", 400),
        ("/fetch?url=x&max_tokens=-1", 400),
        ("/fetch?url=x&max_words=no", 400),
        ("/fetch?url=http%3A%2F%2F10.1.1.1", 403),
        ("/fetch?url=file%3A%2F%2F%2Fetc%2Fhosts", 403),
    ],
)
def test_proxy_invalid_parameters(proxy: CrawlHTTPServer, path: str, code: int) -> None:
    result = request(proxy, path)
    assert result.code == code and "error" in json.loads(result.body)


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "attacker.test"},
        {"Origin": "https://attacker.test"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_browser_origin_and_host_guard(
    proxy: CrawlHTTPServer, headers: dict[str, str]
) -> None:
    assert request(proxy, "/cache/prune", "POST", headers).code == 403


def test_proxy_error_mapping(proxy: CrawlHTTPServer, origin: Origin) -> None:
    origin.routes["/robots.txt"] = HTTPResponse(
        200, {}, b"User-agent: *\nDisallow: /blocked"
    )
    origin.routes["/big"] = HTTPResponse(200, {}, b"x" * 1025)
    origin.routes["/loop"] = HTTPResponse(302, {"Location": "/loop"}, b"")
    assert request(proxy, path_for(origin.url + "/blocked")).code == 403
    assert request(proxy, path_for(origin.url + "/big")).code == 413
    assert request(proxy, path_for(origin.url + "/loop")).code == 502
    assert request(proxy, path_for(origin.url + "/missing")).code == 404


def test_no_forwarding_cookie_header_or_logging_target(
    proxy: CrawlHTTPServer, origin: Origin, capsys: pytest.CaptureFixture[str]
) -> None:
    url = origin.url + "/doc?query=private-query"
    origin.routes["/doc?query=private-query"] = HTTPResponse(
        200,
        {
            "Content-Type": "text/html",
            "Set-Cookie": "origin-cookie",
            "X-Internal": "hidden",
        },
        BODY,
    )
    response = request(
        proxy,
        path_for(url, format="json"),
        headers={"Authorization": "private-auth", "Cookie": "client-cookie"},
    )
    assert response.code == 200
    for record in origin.requests:
        assert "cookie" not in record.headers and "authorization" not in record.headers
    assert "set-cookie" not in response.headers and "x-internal" not in response.headers
    assert b"origin-cookie" not in response.body
    assert b"private-query" not in request(proxy, "/stats").body
    logs = capsys.readouterr()
    assert not logs.out and not logs.err
