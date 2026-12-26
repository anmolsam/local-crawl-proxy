"""Command-line interface for the proxy, cache and offline tools."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .cache import SQLiteCache
from .extract import BUDGETS, extract_html
from .fetcher import DEFAULT_AGENT, CrawlFetcher
from .mcp_server import MCPServer
from .policy import HostLimiter, PolicyError, URLPolicy, canonicalize_url
from .server import DEFAULT_PORT, FORMATS, CrawlHTTPServer, render_result
from .transport import FetchError


def _default_cache() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "local-crawl-proxy" / "cache.sqlite3"


def _policy_args(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--allow-loopback",
        action="store_true",
        help="Permit loopback servers for local tests",
    )
    command.add_argument(
        "--allow-domain",
        action="append",
        default=[],
        metavar="HOST",
        help="Allow a domain and subdomains (repeatable)",
    )
    command.add_argument(
        "--deny-domain",
        action="append",
        default=[],
        metavar="HOST",
        help="Deny a domain and subdomains (repeatable)",
    )
    command.add_argument(
        "--strip-tracking",
        action="store_true",
        help="Drop utm_*, fbclid and gclid parameters",
    )


def _limits(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--max-entries", type=int, default=10000, help="Maximum cached URLs"
    )
    command.add_argument(
        "--max-cache-bytes",
        type=int,
        default=256 * 1024 * 1024,
        help="Maximum stored body bytes",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-crawl-proxy",
        description="Polite HTTP fetching and offline content extraction.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--cache",
        type=Path,
        default=_default_cache(),
        metavar="PATH",
        help="SQLite cache file",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="Run the local HTTP proxy")
    serve.add_argument(
        "--host", "--bind", default="127.0.0.1", help="Bind address (default: 127.0.0.1)"
    )
    serve.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Listen port (default: {DEFAULT_PORT})",
    )
    fetch = commands.add_parser("fetch", help="Fetch a URL or read a fresh cached response")
    fetch.add_argument("url")
    fetch.add_argument("--format", choices=FORMATS, default="markdown")
    stats = commands.add_parser("stats", help="Show persistent cache statistics")
    inspect = commands.add_parser(
        "cache-inspect", help="Look up cached metadata without touching counters"
    )
    inspect.add_argument("url")
    inspect.add_argument("--strip-tracking", action="store_true")
    prune = commands.add_parser("cache-prune", help="Prune expired and excess entries")
    check = commands.add_parser(
        "policy-check", help="Check URL and DNS policy without fetching"
    )
    check.add_argument("url")
    extract = commands.add_parser(
        "extract", help="Extract a UTF-8 HTML file or standard input"
    )
    extract.add_argument("file", nargs="?", default="-")
    extract.add_argument(
        "--base-url", default="", help="Resolve relative links against this URL"
    )
    extract.add_argument(
        "--format", choices=("markdown", "text", "json"), default="markdown"
    )
    mcp = commands.add_parser("mcp", help="Run read-only MCP tools over standard I/O")

    for command in (serve, fetch, stats, inspect, prune, mcp):
        command.add_argument(
            "--cache",
            type=Path,
            default=argparse.SUPPRESS,
            metavar="PATH",
            help="SQLite cache file",
        )
    for command in (serve, fetch, check, mcp):
        _policy_args(command)
    for command in (serve, fetch, prune):
        _limits(command)
    for command in (fetch, extract):
        for key in BUDGETS:
            command.add_argument(
                "--" + key.replace("_", "-"),
                type=int,
                metavar="N",
                help=f"Limit output to N {key[4:]}",
            )
    for command in (serve, fetch):
        command.add_argument("--user-agent", default=DEFAULT_AGENT)
        command.add_argument(
            "--ttl", type=float, default=300, help="Cache freshness in seconds"
        )
        command.add_argument(
            "--robots-ttl", type=float, default=3600, help="Robots freshness in seconds"
        )
        command.add_argument(
            "--timeout", type=float, default=10, help="Socket timeout in seconds"
        )
        command.add_argument(
            "--max-bytes", type=int, default=5 * 1024 * 1024, help="Response size limit"
        )
        command.add_argument("--max-redirects", type=int, default=5)
        command.add_argument(
            "--rate", type=float, default=1.0, help="Requests per second per host"
        )
        command.add_argument("--burst", type=int, default=1, help="Token bucket capacity")
        command.add_argument(
            "--concurrency",
            type=int,
            default=2,
            help="Maximum simultaneous requests per host",
        )
    return parser


def _policy(args: argparse.Namespace) -> URLPolicy:
    return URLPolicy(
        allowlist=args.allow_domain,
        denylist=args.deny_domain,
        allow_loopback=args.allow_loopback,
        strip_tracking=args.strip_tracking,
    )


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _run(args: argparse.Namespace) -> int:
    command = args.command
    budgets = {key: getattr(args, key, None) for key in BUDGETS}
    if command == "extract":
        source = (
            sys.stdin.read()
            if args.file == "-"
            else Path(args.file).read_text(encoding="utf-8")
        )
        doc = extract_html(source, base_url=args.base_url, **budgets)
        if args.format == "json":
            _print_json(doc.as_dict())
        else:
            print(doc.text if args.format == "text" else doc.markdown)
        return 0
    if command == "policy-check":
        try:
            target = _policy(args).validate(args.url)
        except PolicyError as exc:
            _print_json({"allowed": False, "reason": str(exc)})
            return 1
        _print_json({"allowed": True, "url": target.url, "host": target.host})
        return 0
    if command in ("stats", "cache-inspect", "mcp"):
        with SQLiteCache(args.cache, readonly=True) as cache:
            if command == "stats":
                _print_json(cache.stats())
            elif command == "cache-inspect":
                key = canonicalize_url(args.url, strip_tracking=args.strip_tracking)
                entry = cache.peek(key)
                if entry is None:
                    _print_json({"found": False})
                    return 1
                _print_json(
                    {
                        "found": True,
                        "stale": not entry.is_fresh(cache.clock()),
                        **entry.metadata(),
                    }
                )
            else:
                MCPServer(cache, _policy(args)).serve(sys.stdin, sys.stdout)
        return 0
    with SQLiteCache(
        args.cache, max_entries=args.max_entries, max_bytes=args.max_cache_bytes
    ) as cache:
        if command == "cache-prune":
            _print_json({"pruned": cache.prune()})
            return 0
        client = CrawlFetcher(
            cache,
            policy=_policy(args),
            user_agent=args.user_agent,
            ttl=args.ttl,
            robots_ttl=args.robots_ttl,
            timeout=args.timeout,
            max_bytes=args.max_bytes,
            max_redirects=args.max_redirects,
            limiter=HostLimiter(args.rate, args.burst, args.concurrency),
        )
        if command == "serve":

            def _handle_stop(signum: int, _frame: object) -> None:
                raise KeyboardInterrupt

            signal.signal(signal.SIGINT, _handle_stop)
            signal.signal(signal.SIGTERM, _handle_stop)
            with CrawlHTTPServer(client, args.host, args.port) as server:
                print(
                    f"Listening on http://{args.host}:{server.server_port}",
                    file=sys.stderr,
                    flush=True,
                )
                server.serve_forever()
            return 0
        result = client.fetch(args.url, **budgets)
        _, body = render_result(result, args.format)
        if args.format == "raw":
            sys.stdout.buffer.write(body)
        else:
            print(body.decode("utf-8"))
        return int(result.status >= 400)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:
        return 0
    except (PolicyError, FetchError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    except (OSError, sqlite3.Error):
        print("error: file, database, or server unavailable", file=sys.stderr)
    except (ValueError, OverflowError):
        print("error: invalid input or option value", file=sys.stderr)
    return 1
