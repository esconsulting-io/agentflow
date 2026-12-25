"""Slack text syntax for the shared citation renderer."""

from __future__ import annotations

from functools import partial
from html import escape
import re
from typing import Literal
from urllib.parse import quote

from agentflow_core.citations.rendering import CitationDisplay, CitationTextRenderer

SlackTextFormat = Literal["markdown", "mrkdwn", "plain_text"]
_MARKDOWN_LABEL = re.compile(r"([\\`*_\[\]])")


def create_slack_citation_renderer(text_format: SlackTextFormat = "markdown") -> CitationTextRenderer:
    """Create a renderer for one Slack text field or stream."""
    return CitationTextRenderer(
        partial(_format_citation, text_format=text_format), preserve_code_literals=text_format != "plain_text"
    )


def render_slack_citations(text: str, *, text_format: SlackTextFormat = "markdown") -> str:
    """Render one completed Slack text field using the stream parser."""
    return create_slack_citation_renderer(text_format).feed(text, final=True)


def _format_citation(citation: CitationDisplay, *, text_format: SlackTextFormat) -> str:
    if text_format == "plain_text":
        return citation.label
    label = escape(citation.label, quote=False)
    if text_format == "markdown":
        label = _MARKDOWN_LABEL.sub(r"\\\1", label)
    if citation.url is None:
        return label
    url = quote(citation.url, safe=":/?#[]@!$&'*+,;=%-._~")
    if text_format == "mrkdwn":
        return f"<{escape(url, quote=False)}|{label.replace('|', '｜')}>"
    return f"[{label}]({url})"
