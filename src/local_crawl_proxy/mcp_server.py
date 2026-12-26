"""Read-only MCP tools served as one JSON-RPC message per line."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import TextIO

from . import __version__
from .cache import SQLiteCache
from .extract import BUDGETS, extract_html
from .fetcher import extract_entry
from .policy import PolicyError, URLPolicy, canonicalize_url

_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
Payload = dict[str, object]


@dataclass(frozen=True)
class _Tool:
    description: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    budgets: bool = False

    def schema(self, name: str) -> Payload:
        properties: dict[str, Payload] = {
            key: {"type": "string"} for key in self.required + self.optional
        }
        if self.budgets:
            properties.update({key: {"type": "integer", "minimum": 0} for key in BUDGETS})
        return {
            "name": name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": True,
                "openWorldHint": name == "crawl_policy_check",
            },
        }

    def validate(self, args: Payload) -> None:
        if not set(self.required).issubset(args):
            raise _InvalidParams
        for key, value in args.items():
            if key in self.required + self.optional and isinstance(value, str):
                continue
            if self.budgets and key in BUDGETS and type(value) is int and value >= 0:
                continue
            raise _InvalidParams


_TOOLS = {
    "crawl_policy_check": _Tool(
        "Validate an HTTP URL and DNS answers without fetching a page.", ("url",)
    ),
    "crawl_extract_html": _Tool(
        "Extract Markdown, plain text and metadata from supplied HTML.",
        ("html",),
        ("base_url",),
        True,
    ),
    "crawl_cache_stats": _Tool("Inspect cache counters, stored bytes and top hosts."),
    "crawl_cache_lookup": _Tool(
        "Read a cached URL and its extracted content without updating the cache.",
        ("url",),
        budgets=True,
    ),
}


class _InvalidParams(Exception):
    pass


def _error(request_id: object, code: int, message: str) -> Payload:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _content(data: Payload, *, failed: bool = False) -> Payload:
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=True)}],
        "structuredContent": data,
        "isError": failed,
    }


def _reject_constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


class MCPServer:
    """No mutation or upstream fetch methods are exposed to clients."""

    def __init__(self, cache: SQLiteCache, policy: URLPolicy | None = None) -> None:
        self.cache = cache
        self.policy = policy or URLPolicy()

    def _call(self, params: Payload) -> Payload:
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOLS or not isinstance(args, dict):
            raise _InvalidParams
        _TOOLS[name].validate(args)
        budgets = {key: args[key] for key in BUDGETS if key in args}
        if name == "crawl_policy_check":
            try:
                target = self.policy.validate(args["url"])
            except PolicyError as exc:
                return _content({"allowed": False, "reason": str(exc)})
            return _content({"allowed": True, "url": target.url, "host": target.host})
        if name == "crawl_extract_html":
            doc = extract_html(args["html"], base_url=args.get("base_url", ""), **budgets)
            return _content(doc.as_dict())
        if name == "crawl_cache_stats":
            return _content(self.cache.stats())
        key = canonicalize_url(args["url"], strip_tracking=self.policy.strip_tracking)
        entry = self.cache.peek(key)
        if entry is None:
            return _content({"found": False})
        doc = extract_entry(entry).limited(**budgets)
        return _content(
            {
                "found": True,
                "stale": not entry.is_fresh(self.cache.clock()),
                **entry.metadata(),
                **doc.as_dict(),
            }
        )

    def handle(self, request: object) -> Payload | None:
        if not isinstance(request, dict):
            return _error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        method = request.get("method")
        if (
            request.get("jsonrpc") != "2.0"
            or not isinstance(method, str)
            or (request_id is not None and type(request_id) not in (str, int))
        ):
            return _error(None, -32600, "Invalid Request")
        if "id" not in request:
            return None
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        result: Payload
        if method == "initialize":
            protocol = params.get("protocolVersion")
            result = {
                "protocolVersion": protocol if protocol in _PROTOCOLS else _PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "local-crawl-proxy", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [tool.schema(name) for name, tool in _TOOLS.items()]}
        elif method == "tools/call":
            try:
                result = self._call(params)
            except _InvalidParams:
                return _error(request_id, -32602, "Invalid tool name or arguments")
            except (sqlite3.Error, ValueError, OverflowError):
                result = _content(
                    {"error": "tool could not process the input"}, failed=True
                )
        else:
            return _error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, input_stream: TextIO, output_stream: TextIO) -> None:
        for line in input_stream:
            response: Payload | None
            try:
                request = json.loads(line, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                response = _error(None, -32700, "Parse error")
            else:
                response = self.handle(request)
            if response is not None:
                output_stream.write(
                    json.dumps(response, ensure_ascii=True, allow_nan=False) + "\n"
                )
                output_stream.flush()
