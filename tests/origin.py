"""Loopback-only HTTP origin shared by end-to-end tests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from typing import cast

from local_crawl_proxy.transport import HTTPResponse


@dataclass(frozen=True)
class RequestRecord:
    path: str
    headers: dict[str, str]


class Origin(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.routes: dict[str, HTTPResponse | Callable[[RequestRecord], HTTPResponse]] = {}
        self.requests: list[RequestRecord] = []
        self.lock = Lock()

    @property
    def paths(self) -> list[str]:
        with self.lock:
            return [record.path for record in self.requests]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        server = cast(Origin, self.server)
        request = RequestRecord(self.path, {k.lower(): v for k, v in self.headers.items()})
        with server.lock:
            server.requests.append(request)
            route = server.routes.get(self.path, HTTPResponse(404, {}, b"missing"))
        response = route(request) if callable(route) else route
        self.send_response(response.status)
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        if response.body:
            self.wfile.write(response.body)
