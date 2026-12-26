"""A local fetch API. Raw origin bodies are served only as downloads."""

from __future__ import annotations

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .extract import BUDGETS
from .fetcher import CrawlFetcher, FetchResult
from .policy import PolicyError
from .transport import FetchError, ResponseTooLarge

FORMATS = ("markdown", "text", "raw", "json")
DEFAULT_PORT = 8765


def render_result(result: FetchResult, output: str) -> tuple[str, bytes]:
    if output == "raw":
        return "application/octet-stream", result.body
    if output == "json":
        return "application/json; charset=utf-8", json.dumps(
            result.as_dict(), ensure_ascii=False
        ).encode()
    if output == "text":
        return "text/plain; charset=utf-8", result.extraction.text.encode()
    return "text/markdown; charset=utf-8", result.extraction.markdown.encode()


class CrawlHTTPServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(
        self, fetcher: CrawlFetcher, host: str = "127.0.0.1", port: int = DEFAULT_PORT
    ) -> None:
        self.fetcher = fetcher
        super().__init__((host, port), _Handler)
        address = self.server_address[0]
        assert isinstance(address, str)
        names = {host.lower(), address}
        if address == "127.0.0.1":
            names.add("localhost")
        self.authorities = {f"{name}:{self.server_port}" for name in names}
        if self.server_port == 80:
            self.authorities.update(names)


class _Handler(BaseHTTPRequestHandler):
    server: CrawlHTTPServer
    server_version = "local-crawl-proxy"
    sys_version = ""
    timeout = 15

    def log_message(self, format: str, *args: object) -> None:
        # The request target may contain a full URL including private query data.
        pass

    def _send(
        self, status: int, content_type: str, body: bytes, cache: str | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if cache:
            self.send_header("X-Cache", cache)
        if content_type == "application/octet-stream":
            self.send_header("Content-Disposition", "attachment")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: object) -> None:
        self._send(status, "application/json; charset=utf-8", json.dumps(payload).encode())

    def _fetch(self, query: str) -> None:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=8, errors="strict")
        if (
            not params.get("url", [""])[0]
            or any(len(values) != 1 for values in params.values())
            or set(params) - {"url", "format", *BUDGETS}
        ):
            raise ValueError("expected one URL and optional format and budgets")
        output = params.get("format", ["markdown"])[0]
        if output not in FORMATS:
            raise ValueError("invalid format")
        budgets = {key: int(params[key][0]) for key in BUDGETS if key in params}
        result = self.server.fetcher.fetch(params["url"][0], **budgets)
        content_type, body = render_result(result, output)
        self._send(
            result.status,
            content_type,
            body if result.status != 204 else b"",
            result.cache_status,
        )

    def _dispatch(self) -> None:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.authorities:
            self._json(403, {"error": "invalid Host header"})
            return
        if (
            self.headers.get("Origin") not in (None, "http://" + hosts[0])
            or self.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            self._json(403, {"error": "cross-origin requests are disabled"})
            return
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc:
            raise ValueError("expected an origin-form request")
        fetcher = self.server.fetcher
        if self.command == "GET" and parsed.path == "/health":
            self._json(200, {"status": "ok"})
        elif self.command == "GET" and parsed.path == "/stats":
            self._json(200, {"cache": fetcher.cache.stats(), "fetcher": fetcher.stats()})
        elif self.command == "GET" and parsed.path == "/fetch":
            self._fetch(parsed.query)
        elif self.command == "POST" and parsed.path == "/cache/prune":
            self._json(200, {"pruned": fetcher.cache.prune()})
        elif parsed.path in ("/health", "/stats", "/fetch", "/cache/prune"):
            self._json(405, {"error": "method not allowed"})
        else:
            self._json(404, {"error": "unknown endpoint"})

    def do_GET(self) -> None:
        try:
            self._dispatch()
        except PolicyError as exc:
            self._json(403, {"error": str(exc)})
        except ValueError:
            self._json(400, {"error": "invalid request parameters"})
        except ResponseTooLarge as exc:
            self._json(413, {"error": str(exc)})
        except FetchError as exc:
            self._json(502, {"error": str(exc)})
        except sqlite3.Error:
            self._json(500, {"error": "cache operation failed"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_POST = do_GET
