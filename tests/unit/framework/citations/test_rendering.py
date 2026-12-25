"""Protect bounded citation delivery and destination-independent source interpretation."""

from html import escape

import pytest

from agentflow_core.citations.handles import MAX_CITE_OPENER_CHARS
from agentflow_core.citations.rendering import MAX_CITE_BODY_CHARS, CitationDisplay, CitationTextRenderer


def _html_link(citation: CitationDisplay) -> str:
    label = escape(citation.label)
    return f'<a href="{escape(citation.url, quote=True)}">{label}</a>' if citation.url else label


def test_shared_renderer_supports_non_slack_destination_and_preserves_code() -> None:
    text = (
        '`<cite url="https://example.com/literal"/>` '
        '<cite url="https://example.com/report?a=1&amp;b=2" title="Report">Source &amp; detail</cite>'
        ' <cite type="wiki" url="wiki://private/revision" file="Notes"/>'
    )
    expected = (
        '`<cite url="https://example.com/literal"/>` '
        '<a href="https://example.com/report?a=1&amp;b=2">Source &amp; detail</a> Notes'
    )
    renderer = CitationTextRenderer(_html_link)
    assert "".join(renderer.feed(char) for char in text) + renderer.feed("", final=True) == expected


@pytest.mark.parametrize("body_size", [MAX_CITE_BODY_CHARS - 1, MAX_CITE_BODY_CHARS, MAX_CITE_BODY_CHARS + 1])
def test_citation_body_limit_is_independent_of_chunk_boundaries(body_size: int) -> None:
    opener = '<cite url="https://example.com/source">'
    text = opener + "x" * body_size + "</cite> tail"
    expected = (
        f'<a href="https://example.com/source">{"x" * body_size}</a> tail'
        if body_size <= MAX_CITE_BODY_CHARS
        else escape(opener, quote=False) + "x" * body_size + "&lt;/cite&gt; tail"
    )
    assert CitationTextRenderer(_html_link).feed(text, final=True) == expected
    for chunk_size in (1, 7, 1024):
        renderer = CitationTextRenderer(_html_link)
        actual = "".join(renderer.feed(text[i : i + chunk_size]) for i in range(0, len(text), chunk_size))
        assert actual + renderer.feed("", final=True) == expected


@pytest.mark.parametrize("unfinished", ['<cite title="', '<cite title="Source">'])
def test_unfinished_citation_releases_following_answer_before_completion(unfinished: str) -> None:
    # A missing quote or closing tag must not hide the remainder of a live answer.
    text = unfinished + "x" * (MAX_CITE_OPENER_CHARS + MAX_CITE_BODY_CHARS) + " answer continues"
    renderer = CitationTextRenderer(_html_link)
    delivered = "".join(renderer.feed(char) for char in text)
    assert delivered.endswith(" answer continues")
    assert delivered + renderer.feed("", final=True) == CitationTextRenderer(_html_link).feed(text, final=True)


def test_final_unclosed_citation_preserves_answer_instead_of_linking_remainder() -> None:
    text = 'Intro <cite title="Report">The rest of the answer.'
    renderer = CitationTextRenderer(_html_link)
    actual = renderer.feed(text) + renderer.feed("", final=True)
    assert actual == 'Intro &lt;cite title="Report"&gt;The rest of the answer.'


def test_complete_canonical_citation_can_carry_large_source_metadata() -> None:
    # Expanded source descriptions can exceed the incomplete-opener waiting limit.
    text = '<cite url="https://example.com/report" title="Report" description="' + "x" * 20000 + '"></cite>'
    assert CitationTextRenderer(_html_link).feed(text, final=True) == '<a href="https://example.com/report">Report</a>'
