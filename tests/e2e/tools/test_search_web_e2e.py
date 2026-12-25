"""Live MainAgent journeys that must choose ``search_web`` (or not) and carry its citations.

Requires a running AgentFlow API (see ``chat_timeline``) with a real LLM and a Perplexity key. Assertions are
structural: which tools ran, their validated arguments, terminal success, and citation carry-through.
"""

from __future__ import annotations

import html

import pytest

from agentflow_core.bundled.tools.research.search_web import search_web
from agentflow_core.bundled.tools.research.url_context import get_url_context
from tests.e2e.tools.chat_timeline import CITE_URL_RE, chat

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]


async def test_main_agent_answers_a_current_fact_with_one_cited_search_web_call() -> None:
    """Fails when MainAgent stops using search_web for a current fact or drops its returned citation URL."""
    turn = await chat("What is the latest stable PostgreSQL release? Cite your source.")

    searches = turn.calls("search_web")
    assert len(searches) == 1
    search = searches[0]
    search_web.get().args_schema.model_validate(search.arguments)
    assert search.succeeded
    assert search.result["type"] == "search_web_result"
    returned_urls = {source["citation"]["url"] for source in search.result["sources"]}
    cited_urls = {html.unescape(url) for url in CITE_URL_RE.findall(turn.answer)}
    assert returned_urls & cited_urls


async def test_main_agent_reads_a_given_url_instead_of_searching() -> None:
    """Fails when MainAgent searches for a page the user already linked, misreads it, or does not cite it."""
    url = "https://www.postgresql.org/docs/release/"
    turn = await chat(f"Summarize {url} and cite it.")

    assert turn.calls("search_web") == []
    reads = turn.calls("get_url_context")
    assert len(reads) == 1
    read = reads[0]
    get_url_context.get().args_schema.model_validate(read.arguments)
    assert read.succeeded
    assert read.result["type"] == "url_context_result"
    pages = [page for page in read.result["pages"] if page["url"] == url]
    assert len(pages) == 1
    assert pages[0]["status"] == "ok"
    cited_urls = {html.unescape(cited) for cited in CITE_URL_RE.findall(turn.answer)}
    assert cited_urls & {url, pages[0].get("final_url", url)}


async def test_main_agent_answers_a_quick_news_question_without_deep_research() -> None:
    """Fails when MainAgent escalates a quick news lookup to deep_research or skips the web search."""
    turn = await chat("Quick check: what is one notable technology news headline from this week?")

    assert turn.calls("search_web")
    assert turn.calls("deep_research") == []
