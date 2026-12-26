from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from local_crawl_proxy.cache import SQLiteCache
from local_crawl_proxy.mcp_server import MCPServer
from local_crawl_proxy.policy import URLPolicy

URL = "https://a.test/"


@pytest.fixture
def mcp() -> Iterator[MCPServer]:
    with SQLiteCache(readonly=True) as cache:
        yield MCPServer(cache, URLPolicy(resolver=lambda _: ["1.1.1.1"]))


def rpc(method: str, params: object, request_id: object = 1) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def send(server: MCPServer, *requests: object) -> list[dict[str, Any]]:
    stream = io.StringIO("".join(json.dumps(request) + "\n" for request in requests))
    output = io.StringIO()
    server.serve(stream, output)
    return [json.loads(line) for line in output.getvalue().splitlines()]


def call(server: MCPServer, name: str, arguments: object) -> dict[str, Any]:
    response = send(server, rpc("tools/call", {"name": name, "arguments": arguments}))[0]
    assert response["id"] == 1 and response["jsonrpc"] == "2.0"
    result: dict[str, Any] = response["result"]
    assert result["content"][0]["type"] == "text"
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    return result


@pytest.mark.parametrize(
    "version", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "unknown"]
)
def test_initialize_ping_notifications(mcp: MCPServer, version: str) -> None:
    init, pong = send(
        mcp,
        rpc("initialize", {"protocolVersion": version}, "start"),
        {"method": "notifications/initialized", "jsonrpc": "2.0"},
        rpc("ping", {}, 0),
    )
    assert init["id"] == "start"
    result = init["result"]
    assert result["protocolVersion"] == (version if version != "unknown" else "2025-11-25")
    assert result["serverInfo"]["name"] == "local-crawl-proxy"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert pong == {"jsonrpc": "2.0", "id": 0, "result": {}}


def test_tool_surface_and_schema(mcp: MCPServer) -> None:
    tools = send(mcp, rpc("tools/list", {}))[0]["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "crawl_policy_check",
        "crawl_extract_html",
        "crawl_cache_stats",
        "crawl_cache_lookup",
    }
    assert len(tools) == 4
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["inputSchema"]["additionalProperties"] is False
        assert tool["inputSchema"]["type"] == "object"


def test_policy_only_resolves_never_fetches(mcp: MCPServer) -> None:
    result = call(mcp, "crawl_policy_check", {"url": "HTTPS://A.TEST:443/#fragment"})
    assert result["structuredContent"] == {"allowed": True, "url": URL, "host": "a.test"}
    denied = call(mcp, "crawl_policy_check", {"url": "http://127.0.0.1/"})
    assert denied["structuredContent"]["allowed"] is False
    assert not denied["isError"]


def test_pure_extract(mcp: MCPServer) -> None:
    result = call(
        mcp,
        "crawl_extract_html",
        {
            "html": "<h1>Hello</h1>\n<a href='/a'>world</a><script>skip</script>",
            "base_url": URL,
            "max_chars": 5,
        },
    )
    data = result["structuredContent"]
    assert data["text"] == "Hello" and data["truncated"]
    assert data["links"] == [{"text": "world", "url": URL + "a"}]
    assert "skip" not in json.dumps(result)


def test_lookup_missing_and_invalid_url(mcp: MCPServer) -> None:
    assert call(mcp, "crawl_cache_lookup", {"url": URL})["structuredContent"] == {
        "found": False
    }
    result = call(mcp, "crawl_cache_lookup", {"url": "https://private@a.test/"})
    assert result["isError"] and "private" not in json.dumps(result)


def test_readonly_live_lookup_does_not_trigger_dns_or_updates(tmp_path: Path) -> None:
    db = tmp_path / "cache.db"
    with SQLiteCache(db) as writer, SQLiteCache(db, readonly=True) as reader:
        server = MCPServer(reader)
        entry = writer.put(
            URL,
            200,
            {"Content-Type": "text/html", "X-Private": "secret-header"},
            b"<p>hello</p>",
            ttl=0,
        )
        before = writer.stats()
        result = call(server, "crawl_cache_lookup", {"url": URL + "#ref", "max_words": 1})
        data = result["structuredContent"]
        assert data["found"] and data["stale"] and data["text"] == "hello"
        assert "secret-header" not in json.dumps(data)
        assert call(server, "crawl_cache_stats", {})["structuredContent"] == before
        assert writer.peek(URL) == entry and writer.stats() == before


@pytest.mark.parametrize(
    ("request_data", "code"),
    [
        (None, -32600),
        ([], -32600),
        ({"method": "ping", "id": 1}, -32600),
        (rpc("ping", {}, True), -32600),
        (rpc("ping", [], 1), -32602),
        (rpc("other", {}), -32601),
        (rpc("tools/call", {}), -32602),
        (rpc("tools/call", {"name": "crawl_fetch"}), -32602),
        (rpc("tools/call", {"name": "cache_prune"}), -32602),
        (rpc("tools/call", {"name": "crawl_policy_check", "arguments": {}}), -32602),
        (
            rpc("tools/call", {"name": "crawl_cache_stats", "arguments": {"url": URL}}),
            -32602,
        ),
        (
            rpc("tools/call", {"name": "crawl_extract_html", "arguments": {"html": 123}}),
            -32602,
        ),
        (
            rpc(
                "tools/call",
                {"name": "crawl_extract_html", "arguments": {"html": "", "max_chars": -1}},
            ),
            -32602,
        ),
        (
            rpc(
                "tools/call",
                {
                    "name": "crawl_extract_html",
                    "arguments": {"html": "", "max_tokens": True},
                },
            ),
            -32602,
        ),
    ],
)
def test_protocol_errors_are_structured(
    mcp: MCPServer, request_data: object, code: int
) -> None:
    error = send(mcp, request_data)[0]
    assert error["jsonrpc"] == "2.0" and "id" in error and error["error"]["code"] == code


def test_parse_failure_recovers_with_exact_framing(mcp: MCPServer) -> None:
    output = io.StringIO()
    mcp.serve(
        io.StringIO("bad input\nNaN\n" + json.dumps(rpc("ping", {}, "x")) + "\n"), output
    )
    lines = output.getvalue().splitlines()
    assert len(lines) == 3 and output.getvalue().endswith("\n")
    assert json.loads(lines[0])["error"]["code"] == -32700
    assert json.loads(lines[1])["error"]["code"] == -32700
    assert json.loads(lines[2]) == {"jsonrpc": "2.0", "id": "x", "result": {}}


def test_server_started_first_sees_later_fetches(tmp_path: Path) -> None:
    path = tmp_path / "late.sqlite"
    with SQLiteCache(path, readonly=True) as reader:
        server = MCPServer(reader)
        assert call(server, "crawl_cache_stats", {})["structuredContent"]["entries"] == 0
        assert not path.exists()
        with SQLiteCache(path) as writer:
            writer.put(URL, 200, {"Content-Type": "text/html"}, b"<p>arrived</p>")
            result = call(server, "crawl_cache_lookup", {"url": URL})["structuredContent"]
            assert result["found"] and result["text"] == "arrived"
            assert (
                call(server, "crawl_cache_stats", {})["structuredContent"]["entries"] == 1
            )
            assert writer.stats()["hits"] == 0
