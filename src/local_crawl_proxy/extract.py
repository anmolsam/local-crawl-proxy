"""Offline, deterministic HTML extraction with no browser or external parser."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field, replace
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

BUDGETS = ("max_words", "max_chars", "max_tokens")

_SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer", "aside"}
_BLOCKS = {
    "address",
    "article",
    "div",
    "main",
    "p",
    "section",
    "header",
    "figure",
    "figcaption",
    "dl",
    "dt",
    "dd",
    "table",
}
_INLINE = {"strong": "**", "b": "**", "em": "*", "i": "*", "s": "~~", "del": "~~"}
_HEADINGS = {f"h{i}" for i in range(1, 7)}
_CONTAINERS = (
    _BLOCKS
    | _HEADINGS
    | set(_INLINE)
    | {
        "a",
        "title",
        "ul",
        "ol",
        "li",
        "blockquote",
        "pre",
        "code",
        "tr",
        "td",
        "th",
    }
)
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


@dataclass(frozen=True)
class Heading:
    level: int
    text: str


@dataclass(frozen=True)
class Link:
    text: str
    url: str


@dataclass(frozen=True)
class Extraction:
    title: str
    description: str
    canonical_url: str | None
    headings: tuple[Heading, ...]
    links: tuple[Link, ...]
    markdown: str
    text: str
    truncated: bool
    fingerprint: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)

    def limited(
        self,
        max_words: int | None = None,
        max_chars: int | None = None,
        max_tokens: int | None = None,
    ) -> Extraction:
        if any(
            limit is not None and limit < 0 for limit in (max_words, max_chars, max_tokens)
        ):
            raise ValueError("budgets must be non-negative")
        markdown = _truncate(self.markdown, max_words, max_chars, max_tokens)
        text = _truncate(self.text, max_words, max_chars, max_tokens)
        return replace(
            self,
            markdown=markdown,
            text=text,
            truncated=self.truncated or markdown != self.markdown or text != self.text,
        )


def _clean(value: str) -> str:
    return " ".join(value.split())


def _escape(text: str) -> str:
    return re.sub(r"([\\*_\[\]`<>])", r"\\\1", text)


def _link(base: str, href: str) -> str | None:
    if not href or "\\" in href or any(ord(c) < 32 for c in href):
        return None
    try:
        url = urljoin(base, href)
        parts = urlsplit(url)
        if parts.scheme not in ("", "http", "https") or parts.username is not None:
            return None
        if parts.scheme and not parts.hostname:
            return None
    except ValueError:
        return None
    return quote(url, safe=":/?&=#%+;,@!$'-._~")


def _tidy(value: str) -> str:
    lines = (re.sub(" +", " ", line).strip(" ") for line in value.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _inline(source: str, formatted: str) -> str:
    return (
        (" " if source.startswith(" ") else "")
        + formatted
        + (" " if source.endswith(" ") else "")
    )


@dataclass
class _Frame:
    tag: str
    href: str = ""
    number: int = 0
    has_header: bool = False
    markdown: list[str] = field(default_factory=list)
    text: list[str] = field(default_factory=list)

    def append(self, markdown: str, text: str) -> None:
        self.markdown.append(markdown)
        self.text.append(text)


class _Parser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.stack = [_Frame("")]
        self.skipped: list[str] = []
        self.head = False
        self.title = ""
        self.description = ""
        self.canonical: str | None = None
        self.headings: list[Heading] = []
        self.links: list[Link] = []
        self.pre_depth = 0
        self.code_blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self.skipped.append(tag)
        if self.skipped:
            return
        if self.pre_depth:
            if tag == "pre":
                self.pre_depth += 1
            elif tag == "br":
                self.stack[-1].append("\n", "\n")
            return
        attr = {k: (v or "").strip() for k, v in attrs}
        href = attr.get("href", "")
        if tag == "head":
            self.head = True
        elif self.head and tag not in ("base", "meta", "link", "title"):
            self.head = False
        if tag == "base":
            self.base = _link(self.base, href) or self.base
        elif tag == "meta" and attr.get("name", "").lower() == "description":
            self.description = self.description or _clean(attr.get("content", ""))
        elif tag == "link" and "canonical" in attr.get("rel", "").lower().split():
            self.canonical = self.canonical or _link(self.base, href)
        if self.head and tag != "title":
            return
        if tag == "br":
            self.stack[-1].append("\n", "\n")
        elif tag == "hr":
            self.stack[-1].append("\n\n---\n\n", "\n\n")
        elif tag == "img":
            alt = _clean(attr.get("alt", ""))
            if alt:
                self.stack[-1].append(_escape(alt), alt)
        if tag not in _CONTAINERS:
            return
        block = (
            tag in _BLOCKS or tag in _HEADINGS or tag in ("ul", "ol", "pre", "blockquote")
        )
        if tag in ("li", "a") or block:
            for frame in reversed(self.stack):
                if (tag in ("li", "a") and frame.tag == tag) or (
                    block and (frame.tag == "p" or frame.tag in _HEADINGS)
                ):
                    self.handle_endtag(frame.tag)
                    break
                if frame.tag in _BLOCKS or frame.tag in (
                    "ul",
                    "ol",
                    "blockquote",
                    "td",
                    "th",
                ):
                    break
        if len(self.stack) >= 128:
            return
        if tag == "pre":
            self.pre_depth = 1
        frame = _Frame(tag, href)
        if tag == "ol" and re.fullmatch(r"[0-9]{1,9}", attr.get("start", "")):
            frame.number = int(attr["start"]) - 1
        self.stack.append(frame)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.skipped or (self.head and self.stack[-1].tag != "title"):
            return
        data = data.replace("\x00", "\ufffd")
        if not self.pre_depth:
            data = re.sub(r"\s+", " ", data)
        self.stack[-1].append(_escape(data), data)

    def handle_endtag(self, tag: str) -> None:
        if self.skipped:
            if self.skipped[-1] == tag:
                self.skipped.pop()
            return
        if self.pre_depth:
            if tag != "pre":
                return
            self.pre_depth -= 1
            if self.pre_depth:
                return
        if tag == "head":
            self.head = False
        if tag not in _CONTAINERS:
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                while len(self.stack) > index:
                    self._finish()
                return

    def _finish(self) -> None:
        frame = self.stack.pop()
        tag = frame.tag
        parent = self.stack[-1]
        md = "".join(frame.markdown)
        text = "".join(frame.text)
        label = _clean(text)
        if tag == "title":
            self.title = self.title or label
            return
        if tag == "pre":
            text = text.strip("\n")
            fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", text))])
            marker = f"\x00{len(self.code_blocks)}\x00"
            self.code_blocks.append(text)
            md = f"\n\n{fence}\n{marker}\n{fence}\n\n"
            text = f"\n\n{marker}\n\n"
        elif tag == "code" and label:
            tick = "`" * (
                1 + max((len(run) for run in re.findall(r"`+", label)), default=0)
            )
            md = _inline(md, f"{tick}{label}{tick}")
        elif tag in _HEADINGS and label:
            level = int(tag[1])
            self.headings.append(Heading(level, label))
            md = f"\n\n{'#' * level} {md.strip()}\n\n"
            text = f"\n\n{label}\n\n"
        elif tag == "a":
            url = _link(self.base, frame.href)
            if url:
                self.links.append(Link(label or url, url))
                md = _inline(md, f"[{md.strip() or _escape(url)}]({url})")
                text = text or url
        elif tag in _INLINE and label:
            marker = _INLINE[tag]
            md = _inline(md, f"{marker}{md.strip()}{marker}")
        elif tag == "li":
            parent.number += 1
            bullet = f"{parent.number}." if parent.tag == "ol" else "-"
            content = re.sub(r"\n[ \n]*", "\n\t", md.strip())
            md = f"\n{bullet} {content}\n"
            text = f"\n{text.strip()}\n"
        elif tag in ("ol", "ul"):
            md = re.sub(r"\n\s*\n", "\n", md.strip())
            text = re.sub(r"\n\s*\n", "\n", text.strip())
            md, text = f"\n\n{md}\n\n", f"\n\n{text}\n\n"
        elif tag == "blockquote":
            md = "\n".join("> " + line for line in _tidy(md).splitlines())
            md, text = f"\n\n{md}\n\n", f"\n\n{text.strip()}\n\n"
        elif tag in ("td", "th"):
            parent.number += 1
            parent.has_header |= tag == "th"
            cell = _clean(md).replace("|", r"\|")
            md, text = f" {cell} |", " " + _clean(text)
        elif tag == "tr":
            md, text = f"| {md.strip()}\n", f"{text.strip()}\n"
            if parent.number == 0 and frame.number:
                divider = "|" + " --- |" * frame.number + "\n"
                if frame.has_header:
                    md += divider
                else:
                    md = "|" + " |" * frame.number + "\n" + divider + md
            parent.number += 1
        elif tag in _BLOCKS and md.strip():
            md, text = f"\n\n{md.strip()}\n\n", f"\n\n{text.strip()}\n\n"
        parent.append(md, text)

    def render(self) -> tuple[str, str]:
        while len(self.stack) > 1:
            self._finish()
        root = self.stack[0]

        def restore(parts: list[str]) -> str:
            return re.sub(
                r"\x00(\d+)\x00",
                lambda m: self.code_blocks[int(m[1])],
                _tidy("".join(parts)).replace("\t", "    "),
            )

        return restore(root.markdown), restore(root.text)


def _truncate(value: str, words: int | None, chars: int | None, tokens: int | None) -> str:
    end = len(value)
    if chars is not None:
        end = min(end, chars)
    if tokens is not None:
        end = min(end, tokens * 4)
    if words is not None:
        for index, match in enumerate(re.finditer(r"\S+", value)):
            if index == words:
                end = min(end, match.start())
                break
    return value if end == len(value) else value[:end].rstrip()


def extract_html(
    html: str,
    *,
    base_url: str = "",
    max_words: int | None = None,
    max_chars: int | None = None,
    max_tokens: int | None = None,
) -> Extraction:
    """Apply budgets independently to both outputs. A token estimates four characters."""
    parser = _Parser(base_url)
    parser.feed(html.replace("\x00", "\ufffd"))
    parser.close()
    markdown, text = parser.render()
    return Extraction(
        parser.title,
        parser.description,
        parser.canonical,
        tuple(parser.headings),
        tuple(parser.links),
        markdown,
        text,
        False,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
    ).limited(max_words, max_chars, max_tokens)


def extract_text(text: str) -> Extraction:
    """Keep non-HTML text literal, including line breaks and angle brackets."""
    return Extraction(
        "",
        "",
        None,
        (),
        (),
        text,
        text,
        False,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
