from __future__ import annotations

import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from local_crawl_proxy.policy import (
    HostLimiter,
    PolicyError,
    TokenBucket,
    URLPolicy,
    canonicalize_url,
)

from .helpers import Clock


@pytest.mark.parametrize(
    ("original", "canonical"),
    [
        ("HTTP://EXAMPLE.org:80", "http://example.org/"),
        ("https://Example.org:443/a#here", "https://example.org/a"),
        ("https://EXAMPLE.org.:8443", "https://example.org:8443/"),
        ("http://example.org:443", "http://example.org:443/"),
        ("https://example.org:80", "https://example.org:80/"),
        ("http://[2001:4860:0::8888]:80/x", "http://[2001:4860::8888]/x"),
        ("https://bücher.test/ä", "https://xn--bcher-kva.test/%C3%A4"),
        ("https://a.test/?b=2&a=1", "https://a.test/?a=1&b=2"),
        ("https://a.test/?z&x=4&x=3", "https://a.test/?x=3&x=4&z="),
        ("https://a.test/x y?a=b%20c", "https://a.test/x%20y?a=b+c"),
        ("https://a.test/a/%2e%2e/z", "https://a.test/z"),
        ("https://a.test/a/b/../.", "https://a.test/a/"),
        ("https://a.test//a//b", "https://a.test//a//b"),
        ("https://a.test/a%2Fb?x=%26%3D#z", "https://a.test/a%2Fb?x=%26%3D"),
    ],
)
def test_normalization(original: str, canonical: str) -> None:
    assert canonicalize_url(original) == canonical
    assert canonicalize_url(canonical) == canonical


@pytest.mark.parametrize("key", ["utm_source", "UtM_X", "fbclid", "gclid", "GCLID"])
def test_tracking_is_optional(key: str) -> None:
    url = f"https://a.test/?{key}=xyz&other=abc"
    assert key in canonicalize_url(url)
    assert canonicalize_url(url, strip_tracking=True) == "https://a.test/?other=abc"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "foo",
        "//a.test/path",
        "ftp://a.test/",
        "file:///etc/hosts",
        "javascript:alert(1)",
        "http:///path",
        "http://",
        "http://:80/",
        "http://a.test:0",
        "http://a.test:65536",
        "http://a.test:one",
        "http://a.test:",
        "https://user:@a.test/",
        "https://@a.test/",
        "http://[::1",
        "http://[::1]suffix",
        "http://[fe80::1%25en0]",
        "http://127.1",
        "http://2130706433",
        "http://0x7f000001",
        "http://0177.0.0.1",
        "http://x.test\\@a.test",
        "http://%31%32%37.0.0.1",
        "http://x..test/",
        "http://example.test\n/",
        " http://example.test/",
        "http://e.test/a\r\nheader",
        "http://-bad.test/",
        "http://a.test/?bad=%FF",
    ],
)
def test_invalid_url(url: str) -> None:
    with pytest.raises(PolicyError):
        canonicalize_url(url)


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "0.1.2.3",
        "10.1.2.3",
        "100.64.0.1",
        "127.0.0.1",
        "127.255.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "192.0.0.1",
        "192.0.2.13",
        "198.18.0.1",
        "198.51.100.4",
        "203.0.113.25",
        "224.0.0.2",
        "239.255.255.255",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "ff02::1",
        "fe80::1",
        "fc00::1",
        "fd00::123",
        "fec0::1",
        "2001:db8::2",
        "::ffff:127.0.0.1",
        "::ffff:a00:1",
        "2002:7f00:1::",
        "64:ff9b::7f00:1",
    ],
)
def test_block_non_public_literal_and_dns(ip: str) -> None:
    host = f"[{ip}]" if ":" in ip else ip
    policy = URLPolicy(resolver=lambda _: [ip])
    with pytest.raises(PolicyError):
        policy.validate(f"http://{host}/")
    with pytest.raises(PolicyError):
        policy.validate("http://a.test/")


@pytest.mark.parametrize("host", ["127.0.0.2", "[::1]", "localhost", "unit.localhost"])
def test_loopback_is_an_explicit_opt_in(host: str) -> None:
    url = f"http://{host}:8000/"
    with pytest.raises(PolicyError):
        URLPolicy().validate(url)
    target = URLPolicy(allow_loopback=True, resolver=lambda _: ["127.0.0.1"]).validate(url)
    assert target.url == url


@pytest.mark.parametrize("ip", ["10.0.0.1", "169.254.1.1", "fd12::123"])
def test_loopback_does_not_unlock_private_addresses(ip: str) -> None:
    with pytest.raises(PolicyError):
        URLPolicy(allow_loopback=True, resolver=lambda _: [ip]).validate("https://a.test/")


@pytest.mark.parametrize("ips", [[], ["bad"], ["1.1.1.1", "127.0.0.1"], ["fe80::1%eth0"]])
def test_fail_closed_dns(ips: list[str]) -> None:
    with pytest.raises(PolicyError):
        URLPolicy(resolver=lambda _: ips).validate("https://a.test/")


def test_resolver_error_is_policy_failure() -> None:
    def resolve(host: str) -> list[str]:
        raise socket.gaierror(host)

    with pytest.raises(PolicyError, match="DNS lookup failed"):
        URLPolicy(resolver=resolve).validate("https://a.test")


def test_public_literals_skip_dns() -> None:
    assert URLPolicy().validate("https://8.8.8.8").addresses == ("8.8.8.8",)
    assert (
        URLPolicy().validate("http://[2606:4700:4700::1111]/").host
        == "2606:4700:4700::1111"
    )


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("example.org", True),
        ("a.example.org", True),
        ("otherexample.org", False),
        ("example.org.evil", False),
        ("blocked.example.org", False),
        ("sub.blocked.example.org", False),
    ],
)
def test_domain_boundaries_and_precedence(host: str, ok: bool) -> None:
    looked_up: list[str] = []

    def resolve(name: str) -> list[str]:
        looked_up.append(name)
        return ["1.1.1.1", "1.1.1.1", "8.8.8.8"]

    policy = URLPolicy(
        allowlist=["EXAMPLE.ORG."], denylist=["blocked.example.org"], resolver=resolve
    )
    if ok:
        assert policy.validate(f"https://{host}/").addresses == ("1.1.1.1", "8.8.8.8")
        assert looked_up == [host]
    else:
        with pytest.raises(PolicyError):
            policy.validate(f"https://{host}/")
        assert looked_up == []


def test_bucket_refills_and_caps_burst() -> None:
    clock = Clock()
    bucket = TokenBucket(2.0, 2, clock=clock, sleep=clock.sleep)
    assert [bucket.try_acquire() for _ in range(3)] == [True, True, False]
    clock.now += 0.25
    bucket.acquire()
    assert clock.sleeps == [0.25]
    clock.now += 1000
    assert [bucket.try_acquire() for _ in range(3)] == [True, True, False]


@pytest.mark.parametrize("rate", [0, -1, float("inf"), float("nan")])
def test_bad_rate(rate: float) -> None:
    with pytest.raises(ValueError):
        TokenBucket(rate)
    with pytest.raises(ValueError):
        HostLimiter(rate)


def test_crawl_delay_and_host_isolation() -> None:
    clock = Clock()
    limit = HostLimiter(10, clock=clock, sleep=clock.sleep)
    for host, delay in [("A.test", 0.0), ("b.test", 0.0), ("a.test", 2.0), ("a.test", 0.0)]:
        with limit.limit(host, delay):
            pass
    assert clock.sleeps == [2.0, 2.0]


def test_concurrency_and_release_on_exception() -> None:
    limit = HostLimiter(100, burst=10, concurrency=1)
    second = Event()
    started = Event()

    def enter(host: str) -> None:
        started.set()
        with limit.limit(host):
            if host == "a":
                second.set()

    with ThreadPoolExecutor(2) as pool:
        with pytest.raises(RuntimeError), limit.limit("a"):
            work = pool.submit(enter, "a")
            assert started.wait(2)
            pool.submit(enter, "b").result(timeout=2)
            assert not second.is_set()
            raise RuntimeError("release slot")
        work.result(timeout=2)
    assert second.is_set()
