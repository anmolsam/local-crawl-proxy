# local-crawl-proxy

Fetch a public page once and reuse it across agent runs. Get Markdown, plain
text, original bytes, or structured metadata from a Python API, a CLI, or a
loopback HTTP service. Four read-only MCP tools can inspect the cache and
extract supplied HTML without crawling.

**Python 3.10+** · **Standard library only at runtime** · **MIT**

## Quickstart

Install from this checkout. The first example runs entirely offline.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
printf '<h1>Field notes</h1><p>One useful paragraph.</p>\n' | local-crawl-proxy extract
```

```text
# Field notes

One useful paragraph.
```

Fetch a public URL and inspect the result.

```sh
local-crawl-proxy policy-check https://example.org/
local-crawl-proxy fetch https://example.org/ --format json --max-words 250
local-crawl-proxy cache-inspect https://example.org/
local-crawl-proxy stats
```

Start a shared process for multiple clients to reuse robots rules, rate
limits, and in-flight work.

```sh
local-crawl-proxy serve --host 127.0.0.1 --port 8765
```

In another terminal, let `curl` encode the full target URL, including its query.

```sh
curl -sS http://127.0.0.1:8765/health
curl -iG http://127.0.0.1:8765/fetch \
  --data-urlencode 'url=https://example.org/?b=2&a=1' \
  --data-urlencode 'format=markdown'
```

## How a fetch works

```text
 Python API       CLI fetch       HTTP /fetch
     |                |                |
     +----------------+----------------+
                      |
             normalize + validate DNS
                      |
            check robots for origin
                      |
             SQLite WAL lookup -------- fresh --------+
                      |                               |
                  miss / stale                        |
                      |                               |
           singleflight by normalized URL             |
                      |                               |
           host rate + concurrency limits             |
                      |                               |
          pinned HTTP(S) GET via urllib               |
           |                       |                  |
           | redirect              | response         |
           v                       v                  |
  recheck policy, robots     store or refresh --------+
  and limits at each hop                              |
                                              extract + budget
                                                      |
                                      Markdown / text / raw / JSON

 MCP stdio ---- policy check | HTML extraction | cache reads
```

### URL and network safety

- Absolute HTTP and HTTPS URLs only. The proxy rejects credentials, ambiguous
  numeric hosts, invalid ports, control characters, and scoped IPv6 addresses.
  Keys use lowercase scheme and host, normalized paths, sorted query pairs,
  and no fragment or default port. `--strip-tracking` also drops `utm_*`,
  `fbclid`, and `gclid`. The normalized URL goes to the origin. Avoid signed
  URLs and endpoints that depend on parameter order.
- The SSRF guard checks **every** DNS answer. Loopback, private, link-local,
  shared, multicast, and reserved addresses are blocked. The transport dials
  approved numeric addresses while retaining the original hostname for Host,
  TLS certificate verification, and SNI. It ignores ambient proxy settings.
- Repeat `--allow-domain example.org` or `--deny-domain internal.example.org`
  to match a domain and its subdomains. Denials take priority. An allowed
  name still has to resolve to permitted addresses. `--allow-loopback` opens
  loopback only and is intended for local tests.
- Redirects are handled one hop at a time. Each destination passes policy
  checks before any request. Page redirects also check the destination's
  robots rules. Conditional headers go only to the URL that supplied them.
- The default bind address is `127.0.0.1`. Keep this unauthenticated API on a
  trusted machine. Browser requests with a foreign origin or an unexpected
  Host are rejected. The proxy omits access logs, sends no caller cookies or
  authorization headers upstream, and serves raw responses as downloads.

### Robots and pacing

Rules are cached in memory for each scheme, host, and port. The most specific
matching user-agent groups are merged. The longest matching path wins, with
`Allow` winning ties. Patterns support `*` and a trailing `$`. Fractional
`Crawl-delay` values set a minimum interval between request starts. Delays
over 60 seconds cause a refusal so the client never shortens the requested wait.

A missing `robots.txt` (404 or 410) permits access. A 401 or 403 denies access.
Other unsuccessful responses, oversized rules, and transport failures stop
the fetch. Robots requests share the host limiter and have a 512 KiB body cap.
The client requests identity encoding and rejects unexpected encodings.

| Setting | Default | Meaning |
| --- | ---: | --- |
| `--rate` | 1 | Tokens replenished per second per host |
| `--burst` | 1 | Maximum accumulated tokens |
| `--concurrency` | 2 | Simultaneous requests per host |
| `--robots-ttl` | 3600 | Seconds to retain rules in one process |
| `--timeout` | 10 | Socket timeout in seconds |
| `--max-redirects` | 5 | Hops allowed per request chain |
| `--max-bytes` | 5242880 | Maximum page body size in bytes |
| `--ttl` | 300 | Maximum cache freshness in seconds |
| `--max-entries` | 10000 | Cached URL limit |
| `--max-cache-bytes` | 268435456 | Unique body byte limit |

Use `--user-agent` to identify your crawler. Run one proxy to coordinate
pacing across clients. Each separate CLI process has its own limiter.

## Cache and singleflight

The CLI stores a SQLite file under
`$XDG_CACHE_HOME/local-crawl-proxy/cache.sqlite3`, falling back to
`~/.cache/local-crawl-proxy/cache.sqlite3`. Use `--cache PATH` to select a
file. Treat this file and its WAL sidecars as private. They can contain
full URLs, query strings, response headers, and page contents.

URL records retain status, headers, validators, redirect history, timestamps,
hit counts, and a SHA-256 reference to shared body bytes. Writes and LRU
updates are transactional. Identical bodies occupy one blob. Removing the
last reference reclaims the blob. Byte statistics count payloads, excluding
SQLite overhead. `top_hosts` counts stored URLs by host.

Fresh lookups return `HIT`. Stale records supply `If-None-Match` and
`If-Modified-Since` when available. A 304 refreshes metadata and expiry while
retaining the original status and body, yielding `REVALIDATED`. A new response
yields `MISS`. Only cacheable 200 responses persist. `max-age` can shorten the
TTL, `no-cache` forces revalidation, and `no-store`, `private`, or `Vary: *`
prevent storage. Explicit pruning removes expired records before enforcing
the two LRU limits. Writes also enforce both size limits.

Concurrent requests for one key in a fetcher share the upstream operation
and its result or exception. Each caller applies its own output budget.
Separate processes share the file-backed cache. Singleflight runs in memory.

## HTTP API

| Method and path | Result |
| --- | --- |
| `GET /health` | `{"status":"ok"}` |
| `GET /stats` | Persistent `cache` counters and process-local `fetcher` metrics |
| `GET /fetch?url=...&format=markdown` | Origin status, rendered body and `X-Cache: HIT`, `MISS`, or `REVALIDATED` |
| `POST /cache/prune` | `{"pruned":N}` with the number of deleted URL records |

`format` accepts `markdown` (default), `text`, `raw`, and `json`. Rendered
responses accept `max_words`, `max_chars`, and `max_tokens`. JSON combines
URL, final URL, status, cache state, and body metadata with the extraction
fields. A malformed request returns 400, a policy or robots refusal 403, an
oversized body 413, and an upstream transport failure 502.

### Extraction

The stdlib HTML parser drops scripts, styles, noscript, SVG, templates,
navigation, footers, and asides. It extracts `title`, `description`,
`canonical_url`, `headings`, `links`, `markdown`, and `text`. Relative links
resolve against the final URL or HTML base. Scripts never run.

Budgets apply independently to Markdown and text. Words are whitespace-delimited,
characters are Unicode code points, and a token is estimated at four characters.
The tightest limit wins. A cut can end inside Markdown syntax. `truncated`
indicates that either rendering was shortened. Metadata and original bytes are
unaffected. `fingerprint` hashes the complete extracted UTF-8 text. `sha256`
hashes the original body.

## CLI reference

Run `local-crawl-proxy COMMAND --help` for the flags on each command.
`python -m local_crawl_proxy` invokes the same CLI.

| Command | Purpose |
| --- | --- |
| `serve [--host HOST] [--port PORT]` | Run the threaded HTTP service |
| `fetch URL [--format FORMAT]` | Fetch or reuse a page, with raw bytes available on stdout |
| `stats` | Read persistent cache statistics as JSON |
| `cache-inspect URL` | Show metadata and staleness without updating LRU |
| `cache-prune` | Delete expired and excess entries |
| `policy-check URL` | Validate URL and DNS policy without requesting robots or a page |
| `extract [FILE] [--base-url URL]` | Read UTF-8 HTML from a file or stdin, emit Markdown, text or JSON |
| `mcp` | Run read-only tools on stdin and stdout |

`fetch` and `extract` accept `--max-words`, `--max-chars`, and `--max-tokens`.
A blocked policy check, missing cache record, or unsuccessful fetch returns
exit status 1.

## Python API

```python
from local_crawl_proxy import CrawlFetcher, SQLiteCache, URLPolicy

policy = URLPolicy(allowlist=["example.org"], strip_tracking=True)
with SQLiteCache("pages.sqlite3") as cache:
    client = CrawlFetcher(cache, policy=policy, ttl=600)
    page = client.fetch("https://example.org/", max_chars=4000)
    print(page.cache_status, page.entry.sha256)
    print(page.extraction.markdown)
```

`CrawlFetcher()` owns an in-memory cache by default. Pass an existing cache
to retain control over its lifetime. Tests can inject a resolver, clock,
sleeper, robots loader, and single-hop transport. A custom transport receives
a `ValidatedURL` and request headers plus keyword-only `timeout` and
`max_bytes`. It must honor the approved addresses and return one `HTTPResponse`
without automatically following redirects.

## Read-only MCP over stdio

Point an MCP client at the installed executable. Use the same cache file
as the fetcher.

```json
{
  "mcpServers": {
    "local-crawl-proxy": {
      "command": "local-crawl-proxy",
      "args": ["mcp", "--cache", "pages.sqlite3"]
    }
  }
}
```

The server speaks newline-delimited JSON-RPC 2.0. It supports `initialize`,
`ping`, `tools/list`, and `tools/call`. Notifications produce no output.
Each tool returns JSON as text and as `structuredContent`.

| Tool | Arguments | Behavior |
| --- | --- | --- |
| `crawl_policy_check` | `url` | Check URL and DNS answers. This can perform DNS resolution. |
| `crawl_extract_html` | `html`, optional `base_url` and budgets | Parse supplied HTML locally |
| `crawl_cache_stats` | None | Read counters and storage statistics |
| `crawl_cache_lookup` | `url` and optional budgets | Return `found`, freshness and extracted content without fetching |

Example request, on one line, after initialization.

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"crawl_extract_html","arguments":{"html":"<h1>Notes</h1>","max_chars":200}}}
```

The server opens existing files in SQLite read-only mode. It never fetches
pages, prunes, or updates cache counters. SQLite can create WAL and shared
memory sidecars for coordination even on read-only connections. If the file
is missing, the server exposes an empty view until a writer creates the file.
Give trusted clients access only to the cache you intend them to read.

## Development

```sh
python -m pip install . pytest ruff mypy
local-crawl-proxy --help
pytest -q
ruff check .
ruff format --check .
mypy --strict src tests
```

CI runs these checks on Python 3.10, 3.12, and 3.13. Tests use injected
transports, deterministic clocks, temporary SQLite files, and loopback
HTTP servers. They require no external internet access.

## License

[MIT](LICENSE)
