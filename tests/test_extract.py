from __future__ import annotations

import hashlib
import json

import pytest

from local_crawl_proxy.extract import Heading, Link, extract_html


def test_metadata_relative_links_and_nested_text() -> None:
    data = extract_html(
        """<!doctype html><html lang=en>
        <head>
        <title>  A &amp; B  </title>
        <meta NAME="Description" content=" A   small &amp; useful page ">
        <link rel="alternate Canonical" href="/preferred">
        </head>
        <body>
        <h1>Hello <i>you</i></h1>
        <p>Read <a href="../about?x=1&amp;y=2">our <strong>guide</strong></a> now.</p>
        </body></html>""",
        base_url="https://site.test/path/page",
    )
    assert data.title == "A & B"
    assert data.description == "A small & useful page"
    assert data.canonical_url == "https://site.test/preferred"
    assert data.headings == (Heading(1, "Hello you"),)
    assert data.links == (Link("our guide", "https://site.test/about?x=1&y=2"),)
    assert data.text == "Hello you\n\nRead our guide now."
    assert (
        data.markdown
        == "# Hello *you*\n\nRead [our **guide**](https://site.test/about?x=1&y=2) now."
    )
    assert not data.truncated
    assert json.loads(json.dumps(data.as_dict()))["headings"] == [
        {"level": 1, "text": "Hello you"}
    ]


@pytest.mark.parametrize(
    "tag", ["script", "style", "noscript", "svg", "template", "nav", "footer", "aside"]
)
def test_omit_boilerplate_and_metadata(tag: str) -> None:
    data = extract_html(
        f"hello <{tag}><title>noise</title><h1>ignored</h1>"
        f"<a href='/x'>excluded</a></{tag}> world"
    )
    assert data.markdown == data.text == "hello world"
    assert not data.links and not data.headings and not data.title


@pytest.mark.parametrize("level", range(1, 7))
def test_heading_levels(level: int) -> None:
    doc = extract_html(f"<h{level}>Section {level}</h{level}>")
    assert doc.headings == (Heading(level, f"Section {level}"),)
    assert doc.markdown == "#" * level + f" Section {level}"


@pytest.mark.parametrize(
    ("source", "md", "text"),
    [
        ("<p>one</p><p>two</p>", "one\n\ntwo", "one\n\ntwo"),
        ("<p>one<br/>two</p>", "one\ntwo", "one\ntwo"),
        ("<i>hi</i> <b>you</b> <del>old</del>", "*hi* **you** ~~old~~", "hi you old"),
        ("<ul><li>first<li>second</ul>", "- first\n- second", "first\nsecond"),
        ("<ol start=3><li>X</li><li>Y</li></ol>", "3. X\n4. Y", "X\nY"),
        ("<blockquote>one<br>two</blockquote>", "> one\n> two", "one\ntwo"),
        ("<img alt='Example art' src='ignored'>", "Example art", "Example art"),
        ("<code>sum_a</code>", "`sum_a`", "sum_a"),
        (
            "<pre><code>if a:\n    b()\n\n\n    c()</code></pre>",
            "```\nif a:\n    b()\n\n\n    c()\n```",
            "if a:\n    b()\n\n\n    c()",
        ),
        ("<pre>```</pre>", "````\n```\n````", "```"),
        ("<p>&lt;tag&gt; &amp; x&nbsp;y</p>", r"\<tag\> & x y", "<tag> & x y"),
        ("<p>one<p>two", "one\n\ntwo", "one\n\ntwo"),
        ("<nav><aside>skip</aside></nav><svg/>yes", "yes", "yes"),
        ("<p>text <b>open", "text **open**", "text open"),
        ("", "", ""),
    ],
)
def test_markdown(source: str, md: str, text: str) -> None:
    doc = extract_html(source)
    assert doc.markdown == md and doc.text == text
    assert doc.fingerprint == hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize(
    "href",
    [
        "javascript:alert(1)",
        "data:text/plain,abc",
        "file:///local",
        "https://user@a.test",
        "http://[bad",
        "mailto:user@test",
        "",
    ],
)
def test_unsafe_links_leave_text(href: str) -> None:
    doc = extract_html(f'<a href="{href}">visible</a>', base_url="https://a.test/")
    assert not doc.links and doc.text == doc.markdown == "visible"


def test_base_element_and_escape_link_parentheses() -> None:
    doc = extract_html("<base href='https://a.test/dir/'><a href='one (2)'>Here</a>")
    assert doc.links[0].url == "https://a.test/dir/one%20%282%29"
    assert doc.markdown == "[Here](https://a.test/dir/one%20%282%29)"


@pytest.mark.parametrize(
    ("words", "chars", "tokens", "expected", "truncated"),
    [
        (0, None, None, "", True),
        (None, 0, None, "", True),
        (None, None, 0, "", True),
        (2, None, None, "one two", True),
        (None, 5, None, "one t", True),
        (None, None, 2, "one two", True),
        (2, 3, 4, "one", True),
        (3, None, None, "one two three", False),
        (None, 13, None, "one two three", False),
        (4, 400, 400, "one two three", False),
    ],
)
def test_budgets_and_fingerprint(
    words: int | None, chars: int | None, tokens: int | None, expected: str, truncated: bool
) -> None:
    doc = extract_html(
        "<p>one two three</p>", max_words=words, max_chars=chars, max_tokens=tokens
    )
    assert doc.text == doc.markdown == expected
    assert doc.truncated is truncated
    assert doc.fingerprint == extract_html("one two three").fingerprint


def test_unicode_char_budget_and_negative_limits() -> None:
    assert extract_html("é中a", max_chars=2).text == "é中"
    with pytest.raises(ValueError, match="non-negative"):
        extract_html("item", max_chars=-1)


def test_deep_nesting_and_nul_do_not_confuse_preformatted_content() -> None:
    html = "<div>" * 1200 + "\0" + "0\0" + "</div>" * 1200 + "<pre>  indented</pre>"
    doc = extract_html(html)
    assert doc.text == "\ufffd0\ufffd\n\n  indented"


def test_nested_pre_and_forgotten_head_end() -> None:
    doc = extract_html(
        "<head><title>Title</title><p>Useful</p><pre><pre>first</pre>\n  second</pre>"
    )
    assert doc.title == "Title"
    assert doc.text == "Useful\n\nfirst\n  second"
    assert doc.markdown == "Useful\n\n```\nfirst\n  second\n```"


def test_nested_list_keeps_indentation() -> None:
    doc = extract_html("<ul><li>A<ul><li>1</li><li>2</li></ul></li><li>B</li></ul>")
    assert doc.markdown == "- A\n    - 1\n    - 2\n- B"


def test_table_with_header_and_escaped_pipe() -> None:
    doc = extract_html(
        "<table><tr><th>Item</th><th>Count</th></tr>\n<tr><td>One|two</td><td>2</td></tr></table>"
    )
    assert doc.markdown == "| Item | Count |\n| --- | --- |\n| One\\|two | 2 |"
    assert doc.text == "Item Count\nOne|two 2"


def test_inline_spacing_and_heading_implicit_close() -> None:
    doc = extract_html('<h1>Section<p>one<a href="/go"> link </a>two<code> code </code>end')
    assert doc.headings == (Heading(1, "Section"),)
    assert doc.markdown == "# Section\n\none [link](/go) two `code` end"
