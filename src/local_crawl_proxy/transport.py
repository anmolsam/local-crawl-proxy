"""Single-hop HTTP GET with the hostname preserved for TLS and Host."""

from __future__ import annotations

import socket
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from http.client import HTTPConnection
from typing import Protocol
from urllib.request import HTTPHandler, Request

from .policy import ValidatedURL

REDIRECTS = frozenset({301, 302, 303, 307, 308})


class FetchError(Exception):
    """An origin request failed or could not be processed safely."""


class ResponseTooLarge(FetchError):
    """The representation exceeded the configured byte budget."""


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class Transport(Protocol):
    def __call__(
        self,
        target: ValidatedURL,
        headers: Mapping[str, str],
        *,
        timeout: float,
        max_bytes: int,
    ) -> HTTPResponse: ...


def response_headers(items: Iterable[tuple[str, str]]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for name, value in items:
        key = name.lower()
        value = value.strip()
        if key in fields:
            if key in ("location", "content-length", "transfer-encoding"):
                raise FetchError(f"ambiguous {key} headers")
            if key in ("cache-control", "vary", "content-encoding", "connection"):
                value = f"{fields[key]}, {value}"
        fields[key] = value
    return fields


class _PinnedConnection(HTTPConnection):
    def __init__(self, host: str, *, target: ValidatedURL, timeout: float) -> None:
        self._target = target
        self._tls = target.url.startswith("https://")
        self.default_port = 443 if self._tls else 80
        super().__init__(host, timeout=timeout)

    def connect(self) -> None:
        # Only numeric addresses from this hop's policy check reach the socket.
        for index, address in enumerate(self._target.addresses):
            try:
                sock = socket.create_connection((address, self.port), self.timeout)
            except OSError:
                if index + 1 == len(self._target.addresses):
                    raise
                continue
            if self._tls:
                try:
                    context = ssl.create_default_context()
                    sock = context.wrap_socket(sock, server_hostname=self._target.host)
                except BaseException:
                    sock.close()
                    raise
            self.sock = sock
            return
        raise FetchError("missing validated address")


def urllib_transport(
    target: ValidatedURL,
    headers: Mapping[str, str],
    *,
    timeout: float,
    max_bytes: int,
) -> HTTPResponse:
    """Use urllib's one-hop handler directly. No ambient proxy or redirect handlers."""
    request = Request(target.url, headers=dict(headers), method="GET")
    request.timeout = timeout
    connect = partial(_PinnedConnection, target=target)
    with HTTPHandler().do_open(connect, request) as response:
        fields = response_headers(response.getheaders())
        body = b""
        if response.status not in REDIRECTS and response.status != 304:
            if response.length is not None and response.length > max_bytes:
                raise ResponseTooLarge("response exceeds byte limit")
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ResponseTooLarge("response exceeds byte limit")
            if response.length:
                raise FetchError("incomplete response body")
        return HTTPResponse(response.status, fields, body)
