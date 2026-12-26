"""Release checks for common accidental disclosures and runtime dependencies."""

from __future__ import annotations

import ast
import hashlib
import re
import sys
from pathlib import Path

import pytest

from local_crawl_proxy.cache import SQLiteCache
from local_crawl_proxy.mcp_server import MCPServer

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "local_crawl_proxy"


def test_runtime_imports_are_stdlib_only_and_parse_on_310() -> None:
    assert (PACKAGE / "py.typed").is_file()
    files = list(PACKAGE.glob("*.py"))
    assert files
    for file in files:
        tree = ast.parse(file.read_text(encoding="utf-8"), feature_version=(3, 10))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            for name in names:
                assert name.partition(".")[0] in sys.stdlib_module_names, (file.name, name)


@pytest.mark.parametrize(
    "pattern",
    [
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\b(?:gh[pousr]_|github_pat_|sk-)[a-zA-Z0-9_-]{20,}",
        r"\b[A-Za-z]+://[^/\s:@]+:[^/\s@]+@[^/\s]+",
        r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[\w.-]+[/\\]",
        r"(?im)^\s*(?:api_key|access_token|client_secret|password)\s*[:=]\s*['\"][^'\"]{8,}",
    ],
)
def test_no_credentials_or_home_paths(pattern: str) -> None:
    files = [
        *PACKAGE.glob("*.py"),
        *(ROOT / "tests").glob("*.py"),
        *(ROOT / ".github" / "workflows").glob("*.yml"),
        ROOT / "pyproject.toml",
        ROOT / "README.md",
        ROOT / "LICENSE",
    ]
    for file in files:
        assert not re.search(pattern, file.read_text(encoding="utf-8")), file.name


def test_readonly_mcp_keeps_database_content_and_recency_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "local.db"
    with SQLiteCache(path) as cache:
        cache.put("https://unit.test/", 200, {}, b"test")
    before = hashlib.sha256(path.read_bytes()).digest()
    with SQLiteCache(path, readonly=True) as reader:
        server = MCPServer(reader)
        for name, args in [
            ("crawl_cache_lookup", {"url": "https://unit.test/"}),
            ("crawl_cache_stats", {}),
        ]:
            response = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": "read",
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                }
            )
            assert response and "result" in response
    assert hashlib.sha256(path.read_bytes()).digest() == before
