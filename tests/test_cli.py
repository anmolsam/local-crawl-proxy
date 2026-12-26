from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from selectors import EVENT_READ, DefaultSelector
from urllib.parse import urlencode

import pytest

import local_crawl_proxy
from local_crawl_proxy.cache import SQLiteCache
from local_crawl_proxy.cli import main
from local_crawl_proxy.transport import HTTPResponse

from .origin import Origin


def _env() -> dict[str, str]:
    root = Path(local_crawl_proxy.__file__).resolve().parents[1]
    return {**os.environ, "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8"}


@pytest.mark.parametrize(
    "command",
    [
        "serve",
        "fetch",
        "stats",
        "cache-inspect",
        "cache-prune",
        "policy-check",
        "extract",
        "mcp",
    ],
)
def test_command_help(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main([command, "--help"])
    assert exc.value.code == 0
    assert f"local-crawl-proxy {command}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("url", "args", "allowed"),
    [
        ("http://127.0.0.1", [], False),
        ("http://127.0.0.1", ["--allow-loopback"], True),
        ("http://1.1.1.1", ["--deny-domain", "1.1.1.1"], False),
        ("https://8.8.8.8/", ["--allow-domain", "8.8.8.8"], True),
    ],
)
def test_policy_check(
    url: str, args: list[str], allowed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["policy-check", url, *args]) == int(not allowed)
    assert json.loads(capsys.readouterr().out)["allowed"] is allowed


@pytest.mark.parametrize(
    ("fmt", "output"), [("text", "Hello"), ("markdown", "# Hello"), ("json", "Hello")]
)
def test_extract_stdin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fmt: str,
    output: str,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("<h1>Hello</h1><aside>noise</aside>"))
    assert main(["extract", "--format", fmt]) == 0
    result = capsys.readouterr().out
    assert (json.loads(result)["text"] if fmt == "json" else result.strip()) == output


def test_extract_file_and_limit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / "input.html"
    file.write_text("<p>one two three</p><a href='next'>more</a>", encoding="utf-8")
    assert (
        main(
            [
                "extract",
                str(file),
                "--max-words",
                "2",
                "--format",
                "json",
                "--base-url",
                "https://a.test/",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["text"] == "one two" and data["truncated"]
    assert data["links"][0]["url"] == "https://a.test/next"


def test_fetch_cache_inspect_stats_then_prune(
    origin: Origin, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    origin.routes["/doc"] = HTTPResponse(
        200, {"Content-Type": "text/html"}, b"<h2>Title</h2>"
    )
    url = origin.url + "/doc"
    path = str(tmp_path / "crawl.db")
    args = [
        "--cache",
        path,
        "fetch",
        url,
        "--allow-loopback",
        "--burst",
        "2",
        "--format",
        "json",
    ]
    for status in ("MISS", "HIT"):
        assert main(args) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["cache"] == status and data["markdown"] == "## Title"
    assert origin.paths == ["/robots.txt", "/doc", "/robots.txt"]
    assert main(["cache-inspect", url, "--cache", path]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["found"] and not info["stale"] and info["hit_count"] == 1
    assert main(["stats", "--cache", path]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["entries"] == 1 and stats["hits"] == 1
    assert main(["cache-prune", "--cache", path, "--max-entries", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"pruned": 1}
    assert main(["--cache", path, "cache-inspect", url]) == 1
    assert json.loads(capsys.readouterr().out) == {"found": False}


def test_default_cache_and_expired_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "local-crawl-proxy" / "cache.sqlite3"
    assert main(["stats"]) == 0
    assert not path.exists()
    capsys.readouterr()
    with SQLiteCache(path) as cache:
        cache.put("https://a.test", 200, {}, b"", ttl=0)
    assert main(["cache-prune"]) == 0
    assert json.loads(capsys.readouterr().out)["pruned"] == 1


def test_default_policy_blocks_local_fetch(
    origin: Origin, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["fetch", origin.url + "/doc?thing=do-not-log"]) == 1
    output = capsys.readouterr()
    assert not output.out and "error:" in output.err and "do-not-log" not in output.err
    assert not origin.requests


def test_binary_stdout_without_added_newline(
    origin: Origin, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    body = b"\x00\xfe\xffbinary\n\x00"
    origin.routes["/"] = HTTPResponse(
        200, {"Content-Type": "application/octet-stream"}, body
    )
    assert (
        main(["fetch", origin.url, "--allow-loopback", "--format", "raw", "--burst", "2"])
        == 0
    )
    assert capsysbinary.readouterr().out == body


def test_serve_process_and_graceful_shutdown(origin: Origin, tmp_path: Path) -> None:
    origin.routes["/"] = HTTPResponse(200, {"Content-Type": "text/html"}, b"<h1>CLI</h1>")
    cmd = [
        sys.executable,
        "-m",
        "local_crawl_proxy",
        "serve",
        "--port",
        "0",
        "--allow-loopback",
        "--burst",
        "3",
    ]
    with subprocess.Popen(
        cmd,
        env=_env(),
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stderr
            with DefaultSelector() as selector:
                selector.register(proc.stderr, EVENT_READ)
                assert selector.select(timeout=8)
            ready = proc.stderr.readline().strip()
            assert ready.startswith("Listening on http://127.0.0.1:")
            port = int(ready.rsplit(":", 1)[1])
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/fetch?" + urlencode({"url": origin.url}))
                response = client.getresponse()
                assert response.status == 200 and response.read() == b"# CLI"
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0 and not stderr and not stdout
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_real_stdio_mcp_is_read_only(tmp_path: Path) -> None:
    path = tmp_path / "no-create.db"
    records = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "crawl_cache_stats", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "crawl_extract_html",
                "arguments": {"html": "<p>first\nsecond</p>"},
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "local_crawl_proxy", "mcp", "--cache", str(path)],
        input="".join(json.dumps(record) + "\n" for record in records),
        env=_env(),
        text=True,
        capture_output=True,
        timeout=8,
        cwd=tmp_path,
        check=True,
    )
    results = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [item["id"] for item in results] == [1, 2, 3]
    assert results[1]["result"]["structuredContent"]["entries"] == 0
    assert results[2]["result"]["structuredContent"]["text"] == "first second"
    assert not path.exists() and proc.stderr == ""
