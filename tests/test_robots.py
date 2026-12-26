from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from local_crawl_proxy.coalesce import SingleFlight
from local_crawl_proxy.robots import RobotsCache, RobotsRules

from .helpers import Clock, wait_for

RULES = """
# A default group
User-agent: *
Disallow: /secret
Allow: /secret/open
Disallow: /secret/open/inner
Disallow: /*.pdf$
Disallow: /look?*deny=1
Disallow: /same
Allow: /same
Disallow: /prefix*/end$
Disallow: /café
Disallow: /%61rchive
Disallow: /encoded%2fpath
Allow: /$ # home
Crawl-delay: 1.25
"""


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("/", True),
        ("/secret", False),
        ("/secretary", False),
        ("/SECRET", True),
        ("/secret/open", True),
        ("/secret/open/inner/abc", False),
        ("/doc.pdf", False),
        ("/doc.pdf?download=1", True),
        ("/look?a=3&deny=1", False),
        ("/look?ok=1", True),
        ("/same", True),
        ("/prefix/a/b/end", False),
        ("/prefix/end", False),
        ("/prefix/end/next", True),
        ("/caf%C3%A9", False),
        ("/café", False),
        ("/archive", False),
        ("/encoded%2Fpath", False),
        ("/encoded/path", True),
    ],
)
def test_robots_paths(path: str, ok: bool) -> None:
    rules = RobotsRules.parse(RULES)
    assert rules.allowed(path) is ok
    assert rules.allowed("https://site.test" + path + "#fragment") is ok
    assert rules.crawl_delay == 1.25


def test_groups_specificity_merge_and_delay() -> None:
    rules = RobotsRules.parse(
        "\ufeffuser-AGENT: *\nDisallow: /\nCrawl-delay: 99\n"
        "user-agent: Crawler\nDisallow: /generic\n"
        "user-agent: Other\nUser-Agent: MiniCrawler\nDisallow: /one\ncrawl-delay: 1\n"
        "User-Agent: minicrawler\nDisallow: /two\nCrawl-delay: 2\n"
        "user-agent: *\nDisallow: /ignored\n",
        "MiniCrawler/1.0",
    )
    assert not rules.allowed("/one")
    assert not rules.allowed("/two")
    assert rules.allowed("/generic") and rules.allowed("/ignored")
    assert rules.crawl_delay == 2


@pytest.mark.parametrize("bad", ["", "bad", "NaN", "inf", "-1"])
def test_skip_invalid_delay_empty_directives_and_comments(bad: str) -> None:
    rules = RobotsRules.parse(
        f"malformed\nDisallow: /\nUser-agent: *\nDisallow: # all\nCrawl-delay: {bad}\n"
    )
    assert rules.allowed("/x") and rules.crawl_delay == 0.0


def test_no_matching_agent() -> None:
    assert RobotsRules.parse("User-agent: other\nDisallow: /").allowed("/")


def test_glob_with_multiple_stars_and_anchors() -> None:
    rules = RobotsRules.parse("User-agent: *\nDisallow: /a**b*c*d$\n")
    assert not rules.allowed("/aabcccd")
    assert rules.allowed("/acbd")
    assert rules.allowed("/abcdx")


def test_ttl_and_separate_origins() -> None:
    clock = Clock()
    calls: list[str] = []

    def load(url: str) -> str:
        calls.append(url)
        return RULES if len(calls) == 1 else ""

    cache = RobotsCache(load, ttl=5, clock=clock)
    assert not cache.rules_for("https://a.test/foo").allowed("/secret")
    clock.now = 4.99
    assert not cache.rules_for("https://A.test/bar").allowed("/secret")
    assert cache.rules_for("http://a.test/").allowed("/secret")
    assert cache.rules_for("https://a.test:4040/").allowed("/secret")
    clock.now = 5
    assert cache.rules_for("https://a.test/").allowed("/secret")
    assert calls == [
        "https://a.test/robots.txt",
        "http://a.test/robots.txt",
        "https://a.test:4040/robots.txt",
        "https://a.test/robots.txt",
    ]


def test_robots_concurrent_load() -> None:
    calls: list[str] = []
    ready = Barrier(8, timeout=5)

    def load(url: str) -> str:
        calls.append(url)
        return RULES

    cache = RobotsCache(load)

    def read(n: int) -> RobotsRules:
        ready.wait()
        return cache.rules_for(f"https://a.test/page/{n}")

    with ThreadPoolExecutor(8) as pool:
        result = list(pool.map(read, range(8)))
    assert calls == ["https://a.test/robots.txt"]
    assert all(rule is result[0] for rule in result)


@pytest.mark.parametrize("failure", [True, False])
def test_singleflight_shares_outcome_then_releases_key(failure: bool) -> None:
    flight: SingleFlight[object] = SingleFlight()
    ready = Event()
    release = Event()
    expected = object()
    error = ValueError("failed")
    calls: list[int] = []

    def produce() -> object:
        calls.append(1)
        ready.set()
        assert release.wait(5)
        if failure:
            raise error
        return expected

    with ThreadPoolExecutor(12) as pool:
        futures = [pool.submit(flight.do, "key", produce) for _ in range(12)]
        try:
            assert ready.wait(5)
            wait_for(lambda: flight.joined == 11)
        finally:
            release.set()
        for future in futures:
            if failure:
                assert future.exception(timeout=2) is error
            else:
                assert future.result(timeout=2) is expected
    assert len(calls) == 1
    assert flight.do("key", lambda: 42) == 42


def test_singleflight_independent_keys_do_not_serialize() -> None:
    barrier = Barrier(2, timeout=3)
    flight: SingleFlight[int] = SingleFlight()
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(flight.do, key, barrier.wait) for key in ("a", "b")]
        assert sorted(f.result() for f in futures) == [0, 1]


def test_singleflight_recursive_key_fails_without_deadlock() -> None:
    flight: SingleFlight[int] = SingleFlight()
    with pytest.raises(RuntimeError, match="recursive"):
        flight.do("same", lambda: flight.do("same", lambda: 1))


def test_large_multi_agent_group_then_new_agent() -> None:
    body = "User-agent: Other\n" * 1000 + "User-agent: *\n" + "Disallow: /hidden\n" * 1000
    rules = RobotsRules.parse(body + "User-agent: Other\nDisallow: /")
    assert rules.allowed("/") and not rules.allowed("/hidden")


def test_invalid_ttl_and_failed_loader_retry() -> None:
    with pytest.raises(ValueError):
        RobotsCache(lambda _: "", ttl=-1)

    attempts: list[str] = []

    def load(url: str) -> str:
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("offline")
        return RULES

    cache = RobotsCache(load)
    with pytest.raises(OSError):
        cache.rules_for("https://a.test/")
    assert not cache.rules_for("https://a.test/").allowed("/secret")
    assert len(attempts) == 2
