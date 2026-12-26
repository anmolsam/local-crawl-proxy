"""Content-addressed SQLite storage with transactional LRU and hit counters."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from types import TracebackType
from urllib.parse import urlsplit

from .policy import Clock, canonicalize_url

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    hits INTEGER NOT NULL DEFAULT 0, misses INTEGER NOT NULL DEFAULT 0,
    stale_hits INTEGER NOT NULL DEFAULT 0, sequence INTEGER NOT NULL DEFAULT 0,
    bytes_stored INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO metrics(id) VALUES(1);
CREATE TABLE IF NOT EXISTS bodies (
    sha256 TEXT PRIMARY KEY,
    body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    url TEXT PRIMARY KEY, host TEXT NOT NULL, redirects TEXT NOT NULL,
    status INTEGER NOT NULL, headers TEXT NOT NULL, content_type TEXT NOT NULL,
    etag TEXT, last_modified TEXT, sha256 TEXT NOT NULL REFERENCES bodies(sha256),
    fetched_at REAL NOT NULL, expires_at REAL NOT NULL, hit_count INTEGER NOT NULL,
    accessed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS by_hash ON entries(sha256);
CREATE INDEX IF NOT EXISTS by_access ON entries(accessed);
CREATE INDEX IF NOT EXISTS by_expiry ON entries(expires_at);
CREATE INDEX IF NOT EXISTS by_host ON entries(host);
CREATE TRIGGER IF NOT EXISTS count_body AFTER INSERT ON bodies BEGIN
    UPDATE metrics SET bytes_stored = bytes_stored + length(NEW.body);
END;
CREATE TRIGGER IF NOT EXISTS uncount_body AFTER DELETE ON bodies BEGIN
    UPDATE metrics SET bytes_stored = bytes_stored - length(OLD.body);
END;
CREATE TRIGGER IF NOT EXISTS remove_unused AFTER DELETE ON entries BEGIN
    DELETE FROM bodies WHERE sha256 = OLD.sha256
        AND NOT EXISTS (SELECT 1 FROM entries WHERE sha256 = OLD.sha256);
END;
CREATE TRIGGER IF NOT EXISTS replace_unused AFTER UPDATE OF sha256 ON entries
WHEN NEW.sha256 != OLD.sha256 BEGIN
    DELETE FROM bodies WHERE sha256 = OLD.sha256
        AND NOT EXISTS (SELECT 1 FROM entries WHERE sha256 = OLD.sha256);
END;
"""

_EXCLUDED = frozenset(
    {
        "authorization",
        "authentication-info",
        "proxy-authorization",
        "proxy-authentication-info",
        "x-api-key",
        "x-auth-token",
        "cookie",
        "set-cookie",
        "set-cookie2",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def clean_headers(headers: Mapping[str, str]) -> dict[str, str]:
    per_hop = {
        field.strip().lower()
        for name, value in headers.items()
        if name.lower() == "connection"
        for field in value.split(",")
    }
    return {
        name.lower(): value.strip()
        for name, value in headers.items()
        if name.lower() not in _EXCLUDED
        and name.lower() not in per_hop
        and not any(c in name or c in value for c in "\r\n\x00")
    }


def _expiry(now: float, ttl: float) -> float:
    if ttl < 0 or not math.isfinite(now + ttl):
        raise ValueError("invalid TTL")
    return now + ttl


@dataclass(frozen=True)
class CacheEntry:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    content_type: str
    etag: str | None
    last_modified: str | None
    sha256: str
    fetched_at: float
    expires_at: float
    hit_count: int
    redirects: tuple[str, ...] = ()

    @property
    def final_url(self) -> str:
        return self.redirects[-1] if self.redirects else self.url

    def is_fresh(self, now: float) -> bool:
        return now < self.expires_at

    def conditional_headers(self) -> dict[str, str]:
        result = {}
        if self.etag:
            result["If-None-Match"] = self.etag
        if self.last_modified:
            result["If-Modified-Since"] = self.last_modified
        return result

    def metadata(self) -> dict[str, object]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "status": self.status,
            "content_type": self.content_type,
            "bytes": len(self.body),
            "sha256": self.sha256,
            "fetched_at": self.fetched_at,
            "expires_at": self.expires_at,
            "hit_count": self.hit_count,
        }


class SQLiteCache:
    """One serialized connection per instance. File-backed caches use WAL."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        max_entries: int = 10000,
        max_bytes: int = 256 * 1024 * 1024,
        clock: Clock = time.time,
        readonly: bool = False,
    ) -> None:
        if max_entries < 0 or max_bytes < 0:
            raise ValueError("cache limits cannot be negative")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.clock = clock
        self.readonly = readonly
        self._lock = Lock()
        file = Path(path).expanduser().absolute()
        self._pending = (
            file if readonly and str(path) != ":memory:" and not file.exists() else None
        )
        memory = str(path) == ":memory:" or self._pending is not None
        if memory:
            database = ":memory:"
        elif readonly:
            database = file.as_uri() + "?mode=ro"
        else:
            file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            database = str(file)
        self._db = self._connect(database, readonly, initialize=not readonly or memory)

    @staticmethod
    def _connect(database: str, readonly: bool, *, initialize: bool) -> sqlite3.Connection:
        db = sqlite3.connect(database, uri=readonly, check_same_thread=False, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if initialize:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
            if readonly:
                db.execute("PRAGMA query_only=ON")
        except BaseException:
            db.close()
            raise
        return db

    def _connection(self) -> sqlite3.Connection:
        # A read-only tool may be started before the first writer creates the cache.
        if self._pending is not None and self._pending.is_file():
            reader = self._connect(
                self._pending.as_uri() + "?mode=ro", True, initialize=False
            )
            self._db.close()
            self._db = reader
            self._pending = None
        return self._db

    def __enter__(self) -> SQLiteCache:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._pending = None
            self._db.close()

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        if write and self.readonly:
            raise PermissionError("cache is read-only")
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> CacheEntry | None:
        row = db.execute(
            "SELECT e.*, b.body FROM entries e JOIN bodies b USING (sha256) WHERE url=?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        return CacheEntry(
            key,
            row["status"],
            json.loads(row["headers"]),
            row["body"],
            row["content_type"],
            row["etag"],
            row["last_modified"],
            row["sha256"],
            row["fetched_at"],
            row["expires_at"],
            row["hit_count"],
            tuple(json.loads(row["redirects"])),
        )

    def peek(self, url: str) -> CacheEntry | None:
        """Inspect a record, including expired data, without affecting metrics or LRU."""
        key = canonicalize_url(url)
        with self._lock:
            return self._read(self._connection(), key)

    def get(self, url: str) -> CacheEntry | None:
        """Count a lookup. Stale results remain available for revalidation."""
        if self.readonly:
            return self.peek(url)
        key = canonicalize_url(url)
        with self._transaction() as db:
            entry = self._read(db, key)
            if entry is None:
                db.execute("UPDATE metrics SET misses=misses+1")
                return None
            if entry.is_fresh(self.clock()):
                db.execute("UPDATE metrics SET hits=hits+1, sequence=sequence+1")
            else:
                db.execute(
                    "UPDATE metrics SET stale_hits=stale_hits+1, sequence=sequence+1"
                )
            db.execute(
                "UPDATE entries SET hit_count=hit_count+1, accessed=(SELECT sequence FROM metrics) WHERE url=?",
                (key,),
            )
            return replace(entry, hit_count=entry.hit_count + 1)

    def put(
        self,
        url: str,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        *,
        ttl: float = 300.0,
        redirects: tuple[str, ...] = (),
        store: bool = True,
    ) -> CacheEntry:
        """Store one URL record, sharing identical bytes across URLs."""
        key = canonicalize_url(url)
        now = self.clock()
        fields = clean_headers(headers)
        entry = CacheEntry(
            key,
            status,
            fields,
            body,
            fields.get("content-type", "application/octet-stream"),
            fields.get("etag"),
            fields.get("last-modified"),
            hashlib.sha256(body).hexdigest(),
            now,
            _expiry(now, ttl),
            0,
            tuple(canonicalize_url(hop) for hop in redirects),
        )
        with self._transaction() as db:
            if not store or len(body) > self.max_bytes or self.max_entries == 0:
                db.execute("DELETE FROM entries WHERE url=?", (key,))
                return entry
            db.execute("INSERT OR IGNORE INTO bodies VALUES (?, ?)", (entry.sha256, body))
            db.execute("UPDATE metrics SET sequence=sequence+1")
            db.execute(
                """INSERT INTO entries
                   (url, host, redirects, status, headers, content_type, etag, last_modified,
                    sha256, fetched_at, expires_at, hit_count, accessed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, (SELECT sequence FROM metrics))
                   ON CONFLICT(url) DO UPDATE SET
                    redirects=excluded.redirects, status=excluded.status, headers=excluded.headers,
                    content_type=excluded.content_type, etag=excluded.etag,
                    last_modified=excluded.last_modified, sha256=excluded.sha256,
                    fetched_at=excluded.fetched_at, expires_at=excluded.expires_at,
                    accessed=excluded.accessed""",
                (
                    key,
                    urlsplit(key).hostname,
                    json.dumps(entry.redirects),
                    status,
                    json.dumps(fields, sort_keys=True),
                    entry.content_type,
                    entry.etag,
                    entry.last_modified,
                    entry.sha256,
                    now,
                    entry.expires_at,
                ),
            )
            count = db.execute(
                "SELECT hit_count FROM entries WHERE url=?", (key,)
            ).fetchone()[0]
            self._enforce_limits(db)
            return replace(entry, hit_count=count)

    def refresh(
        self,
        url: str,
        *,
        ttl: float,
        headers: Mapping[str, str] | None = None,
        redirects: tuple[str, ...] | None = None,
        expected: CacheEntry | None = None,
        store: bool = True,
    ) -> CacheEntry | None:
        """Apply a 304 to a stored representation without replacing the body."""
        key = canonicalize_url(url)
        with self._transaction() as db:
            entry = self._read(db, key)
            if entry is None:
                return None
            if expected is not None and (
                entry.sha256 != expected.sha256
                or entry.fetched_at != expected.fetched_at
                or entry.conditional_headers() != expected.conditional_headers()
                or entry.final_url != expected.final_url
            ):
                return None
            now = self.clock()
            updates = clean_headers(headers or {})
            updates.pop("content-length", None)
            fields = {**entry.headers, **updates}
            chain = (
                entry.redirects
                if redirects is None
                else tuple(canonicalize_url(hop) for hop in redirects)
            )
            refreshed = replace(
                entry,
                headers=fields,
                content_type=fields.get("content-type", entry.content_type),
                etag=fields.get("etag"),
                last_modified=fields.get("last-modified"),
                fetched_at=now,
                expires_at=_expiry(now, ttl),
                redirects=chain,
            )
            if not store:
                db.execute("DELETE FROM entries WHERE url=?", (key,))
                return refreshed
            db.execute("UPDATE metrics SET sequence=sequence+1")
            db.execute(
                """UPDATE entries SET headers=?, content_type=?, etag=?, last_modified=?,
                   fetched_at=?, expires_at=?, redirects=?, accessed=(SELECT sequence FROM metrics)
                   WHERE url=?""",
                (
                    json.dumps(fields, sort_keys=True),
                    refreshed.content_type,
                    refreshed.etag,
                    refreshed.last_modified,
                    now,
                    refreshed.expires_at,
                    json.dumps(chain),
                    key,
                ),
            )
            return refreshed

    def delete(self, url: str) -> bool:
        with self._transaction() as db:
            return (
                db.execute(
                    "DELETE FROM entries WHERE url=?", (canonicalize_url(url),)
                ).rowcount
                > 0
            )

    def _enforce_limits(self, db: sqlite3.Connection) -> int:
        count = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        removed = 0
        while removed < count and (
            count - removed > self.max_entries
            or (
                db.execute("SELECT bytes_stored FROM metrics").fetchone()[0]
                > self.max_bytes
            )
        ):
            db.execute(
                "DELETE FROM entries WHERE url=(SELECT url FROM entries ORDER BY accessed LIMIT 1)"
            )
            removed += 1
        return removed

    def prune(self) -> int:
        """Remove expired entries, then evict LRU entries until both limits hold."""
        with self._transaction() as db:
            removed = db.execute(
                "DELETE FROM entries WHERE expires_at<=?", (self.clock(),)
            ).rowcount
            return removed + self._enforce_limits(db)

    def stats(self) -> dict[str, object]:
        with self._transaction(write=False) as db:
            metrics = db.execute(
                "SELECT hits, misses, stale_hits, bytes_stored FROM metrics"
            ).fetchone()
            hosts = db.execute(
                "SELECT host, COUNT(*) AS n FROM entries GROUP BY host ORDER BY n DESC, host LIMIT 10"
            )
            return {
                **dict(metrics),
                "entries": db.execute("SELECT COUNT(*) FROM entries").fetchone()[0],
                "bodies": db.execute("SELECT COUNT(*) FROM bodies").fetchone()[0],
                "top_hosts": {row[0]: row[1] for row in hosts},
            }
