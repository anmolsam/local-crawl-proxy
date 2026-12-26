from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from local_crawl_proxy.cache import SQLiteCache

from .helpers import Clock

A, B, C = "https://a.test/", "https://b.test/", "https://c.test/"
FIELDS = {
    "Content-Type": "text/plain; charset=utf-8",
    "ETag": '"v1"',
    "Last-Modified": "Fri, 02 Jan 2026 12:00:00 GMT",
    "X-Test": "metadata",
    "Content-Length": "3",
}


def test_wal_persistence_and_normalized_key(tmp_path: Path) -> None:
    file = tmp_path / "nested" / "cache.sqlite"
    with SQLiteCache(file) as cache:
        saved = cache.put(
            "HTTPS://A.test:443#tag", 203, FIELDS, b"\x00\xffx", redirects=(B, C)
        )
        assert saved.url == A
        assert saved.final_url == C and saved.redirects == (B, C)
        assert saved.sha256 == hashlib.sha256(b"\x00\xffx").hexdigest()
        assert saved.content_type == FIELDS["Content-Type"]
        with closing(sqlite3.connect(file)) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with SQLiteCache(file) as reopened:
        assert reopened.peek(A) == saved
        assert reopened.get("https://absent.test/") is None
        assert reopened.stats()["misses"] == 1
    with SQLiteCache(file) as again:
        assert again.stats()["misses"] == 1


def test_counters_stale_boundary_and_top_hosts() -> None:
    clock = Clock()
    with SQLiteCache(clock=clock) as cache:
        assert cache.get(A) is None
        cache.put(A, 200, {}, b"abc", ttl=10)
        cache.put(A + "other", 200, {}, b"abc")
        cache.put(B, 200, {}, b"de")
        found = cache.get(A)
        assert found and found.is_fresh(clock()) and found.hit_count == 1
        clock.now = 10
        stale = cache.get(A)
        assert stale and not stale.is_fresh(clock()) and stale.hit_count == 2
        assert cache.peek(A) == stale
        assert cache.stats() == {
            "hits": 1,
            "misses": 1,
            "stale_hits": 1,
            "bytes_stored": 5,
            "entries": 3,
            "bodies": 2,
            "top_hosts": {"a.test": 2, "b.test": 1},
        }


@pytest.mark.parametrize("fields", [{}, {"etag": "abc"}, {"LAST-MODIFIED": "date"}, FIELDS])
def test_conditional_headers(fields: dict[str, str]) -> None:
    with SQLiteCache() as cache:
        entry = cache.put(A, 200, fields, b"")
        expected = {}
        for name, value in fields.items():
            if name.lower() == "etag":
                expected["If-None-Match"] = value
            if name.lower() == "last-modified":
                expected["If-Modified-Since"] = value
        assert entry.conditional_headers() == expected


def test_304_keeps_representation_and_merges_validators() -> None:
    clock = Clock()
    with SQLiteCache(clock=clock) as cache:
        first = cache.put(A, 200, FIELDS, b"one", ttl=1, redirects=(B,))
        clock.now = 15
        cache.get(A)
        entry = cache.refresh(
            A,
            ttl=8,
            headers={"etag": '"v2"', "content-length": "0", "set-cookie": "ignore"},
        )
        assert entry and entry == cache.peek(A)
        assert entry.etag == '"v2"' and entry.last_modified == first.last_modified
        assert entry.body == b"one" and entry.status == 200 and entry.sha256 == first.sha256
        assert entry.headers["content-length"] == "3" and "set-cookie" not in entry.headers
        assert entry.final_url == B and entry.hit_count == 1
        assert entry.fetched_at == 15 and entry.expires_at == 23
        assert cache.stats()["bytes_stored"] == 3
        assert cache.refresh(C, ttl=1) is None


def test_duplicate_reference_cleanup_on_delete_and_replace() -> None:
    with SQLiteCache() as cache:
        for url in (A, B):
            cache.put(url, 200, {}, b"same")
        assert cache.stats()["bytes_stored"] == 4
        cache.put(B, 200, {}, b"other")
        assert cache.stats()["bytes_stored"] == 9
        assert cache.delete(A) and not cache.delete(A)
        assert cache.stats()["bytes_stored"] == 5
        cache.put(B, 200, {}, b"x")
        assert cache.stats()["bytes_stored"] == 1
        assert cache.delete(B)
        assert cache.stats()["bodies"] == 0


@pytest.mark.parametrize("by_size", [True, False])
def test_lru_uses_real_access_order_even_with_fixed_clock(by_size: bool) -> None:
    with SQLiteCache(
        max_entries=10 if by_size else 2, max_bytes=6 if by_size else 100, clock=Clock()
    ) as cache:
        cache.put(A, 200, {}, b"one")
        cache.put(B, 200, {}, b"two")
        cache.get(A)
        cache.peek(B)
        cache.put(C, 200, {}, b"new")
        assert cache.peek(B) is None
        assert cache.peek(A) and cache.peek(C)


def test_byte_limit_counts_physical_bodies_only() -> None:
    with SQLiteCache(max_bytes=3) as cache:
        for url in (A, B):
            cache.put(url, 200, {}, b"one")
        assert cache.stats()["entries"] == 2
        cache.put(C, 200, {}, b"two")
        assert cache.stats()["entries"] == 1 and cache.peek(C)


def test_large_response_does_not_flush_other_entries() -> None:
    with SQLiteCache(max_bytes=5) as cache:
        cache.put(A, 200, {}, b"one")
        cache.put(B, 200, {}, b"x")
        assert cache.put(B, 200, {}, b"oversize").body == b"oversize"
        assert cache.peek(A) and not cache.peek(B)


def test_expiry_and_reopened_cache_prune(tmp_path: Path) -> None:
    path = tmp_path / "cache.db"
    clock = Clock()
    with SQLiteCache(path, clock=clock) as cache:
        cache.put(A, 200, {}, b"one", ttl=1)
        cache.put(B, 200, {}, b"two")
        cache.put(C, 200, {}, b"two")
    clock.now = 1
    with SQLiteCache(path, max_entries=1, clock=clock) as cache:
        assert cache.prune() == 2
        assert cache.peek(C) and cache.stats()["bytes_stored"] == 3
        assert cache.prune() == 0


def test_readonly_missing_file_stays_absent(tmp_path: Path) -> None:
    db = tmp_path / "absent" / "cache.sqlite"
    with SQLiteCache(db, readonly=True) as cache:
        assert cache.stats()["entries"] == 0 and cache.get(A) is None
        with pytest.raises(PermissionError):
            cache.put(A, 200, {}, b"x")
        with pytest.raises(PermissionError):
            cache.prune()
        with pytest.raises(PermissionError):
            cache.delete(A)
    assert not db.parent.exists()


def test_readonly_sees_live_wal_and_never_touches_lru(tmp_path: Path) -> None:
    path = tmp_path / "a # ? cache.sqlite"
    with (
        SQLiteCache(path, max_entries=2) as writer,
        SQLiteCache(path, readonly=True) as reader,
    ):
        entry = writer.put(A, 200, {}, b"one")
        writer.put(B, 200, {}, b"two")
        assert reader.get(A) == entry and reader.stats()["hits"] == 0
        writer.put(C, 200, {}, b"new")
        assert reader.peek(A) is None and reader.peek(C)


def test_concurrent_instances_atomic_counters(tmp_path: Path) -> None:
    file = tmp_path / "cache.sqlite"
    with SQLiteCache(file) as left, SQLiteCache(file) as right:
        left.put(A, 200, {}, b"initial")

        def use_cache(n: int) -> None:
            cache = left if n % 2 else right
            assert cache.get(A)
            cache.put(B + str(n), 200, {}, b"shared")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(use_cache, range(80)))
        assert left.stats()["hits"] == 80
        entry = right.peek(A)
        assert entry and entry.hit_count == 80
        assert right.stats()["entries"] == 81 and right.stats()["bodies"] == 2


@pytest.mark.parametrize("ttl", [-1.0, float("nan"), float("inf")])
def test_invalid_ttl_leaves_previous_record(ttl: float) -> None:
    with SQLiteCache() as cache:
        entry = cache.put(A, 200, {}, b"first")
        with pytest.raises(ValueError):
            cache.put(A, 200, {}, b"bad", ttl=ttl)
        with pytest.raises(ValueError):
            cache.refresh(A, ttl=ttl)
        assert cache.peek(A) == entry


def test_strips_sensitive_and_multiline_headers() -> None:
    with SQLiteCache() as cache:
        saved = cache.put(
            A,
            200,
            {
                "Set-Cookie": "private",
                "Authorization": "private",
                "COOKIE": "private",
                "Proxy-Authorization": "private",
                "Unsafe": "a\r\nb",
                "X-Other": "ok",
            },
            b"one",
        )
        assert saved.headers == {"x-other": "ok"}
        assert cache.peek(A) == saved


def test_auth_and_connection_specific_fields_are_not_persisted() -> None:
    with SQLiteCache() as cache:
        entry = cache.put(
            A,
            200,
            {
                "Connection": "keep-alive, X-Per-Hop",
                "X-Per-Hop": "local",
                "X-Api-Key": "value",
                "Authentication-Info": "unused",
                "X-Auth-Token": "value",
                "Content-Type": "text/plain",
            },
            b"ok",
        )
        assert entry.headers == {"content-type": "text/plain"}
