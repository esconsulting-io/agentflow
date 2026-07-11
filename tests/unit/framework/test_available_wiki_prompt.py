from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_agent_name, set_available_tool_names
from framework.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import PromptBlockEmpty
from framework.prompts.runtime_blocks import get_default_dynamic_block_ids
from prompts.dynamic.available_wiki import PROMPT as available_wiki_prompt
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _summary(path: str) -> WikiPageSummaryData:
    return WikiPageSummaryData(
        owner_user_id=canonical_test_user_id("u1"),
        path=path,
        size_chars=10,
        created_at=datetime(2026, 5, 24, 12, 0, 0),
        updated_at=datetime(2026, 5, 24, 12, 0, 0),
    )


def _directory(name: str, page_count: int) -> WikiDirectorySummaryData:
    return WikiDirectorySummaryData(name=name, page_count=page_count)


@pytest.fixture(autouse=True)
def _context():
    clear_context()
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="agent-main"
    )
    set_available_tool_names(["load_wiki"])
    yield
    clear_context()


async def test_available_wiki_raises_empty_without_user_context() -> None:
    clear_context()
    with pytest.raises(PromptBlockEmpty):
        await available_wiki_prompt.render()


async def test_available_wiki_is_default_dynamic_prompt_block() -> None:
    assert "available_wiki" in get_default_dynamic_block_ids("MainAgent", role=ExecutionType.AGENT)


async def test_available_wiki_skips_cache_when_load_wiki_unavailable() -> None:
    set_available_tool_names([])
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=1)),
        pytest.raises(available_wiki_prompt.SkipPromptBlockCache),
    ):
        await available_wiki_prompt.render()


async def test_available_wiki_fallback_context_uses_runtime_agent_name() -> None:
    set_agent_name("WikiPreviewAgent")
    captured_agent_name = None

    def _current(*, agent_name: str, role: ExecutionType | str | None = None):
        nonlocal captured_agent_name
        captured_agent_name = agent_name
        return available_wiki_prompt.PromptContext(
            agent_name=agent_name,
            role=role,
            available_tool_names=frozenset({"load_wiki"}),
        )

    with (
        patch.object(available_wiki_prompt.PromptContext, "current", side_effect=_current),
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=0)),
        pytest.raises(PromptBlockEmpty),
    ):
        await available_wiki_prompt.render()

    assert captured_agent_name == "WikiPreviewAgent"


async def test_available_wiki_raises_empty_when_no_pages() -> None:
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=0)),
        patch.object(
            available_wiki_prompt,
            "list_wiki_page_summaries",
            new=AsyncMock(side_effect=AssertionError("empty wiki should not list root pages")),
        ),
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(side_effect=AssertionError("empty wiki should not list directories")),
        ),
        pytest.raises(PromptBlockEmpty),
    ):
        await available_wiki_prompt.render()


async def test_available_wiki_renders_map() -> None:
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=1)),
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
    ):
        rendered = await available_wiki_prompt.render()

    assert "<page_count>1</page_count>" in rendered
    assert '<top_level_directories limit="40" truncated="false" />' in rendered
    assert '<root_pages limit="20" truncated="false" />' in rendered
    assert "organized like a folder tree" in rendered
    assert "Use attachments, search_attachments, and read_file for raw evidence" in rendered


async def test_available_wiki_renders_directories_and_root_pages_only() -> None:
    summaries = [
        _summary("home.md"),
        _summary("projects/acme.md"),
        _summary("projects/zephyr.md"),
        _summary("topics/memory.md"),
    ]
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=4)),
        patch.object(
            available_wiki_prompt,
            "list_wiki_page_summaries",
            new=AsyncMock(return_value=summaries),
        ) as mock_pages,
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(return_value=[_directory("projects", 2), _directory("topics", 1)]),
        ) as mock_directories,
    ):
        rendered = await available_wiki_prompt.render()

    mock_pages.assert_awaited_once_with(
        canonical_test_user_id("u1"), limit=available_wiki_prompt.MAX_ROOT_PAGE_QUERY_ROWS
    )
    mock_directories.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        limit=available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS,
    )
    assert '<directory name="projects" pages="2" />' in rendered
    assert '<directory name="topics" pages="1" />' in rendered
    assert '<page path="home.md"' in rendered
    assert '<page path="projects/acme.md"' not in rendered
    assert "updated_at=" not in rendered


async def test_available_wiki_truncates_root_pages_with_notice() -> None:
    summaries = [_summary(f"root-page-{i:03d}.md") for i in range(21)]
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=21)),
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=summaries)),
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(return_value=[]),
        ),
    ):
        rendered = await available_wiki_prompt.render()

    assert 'truncated="true"' in rendered
    assert 'path="root-page-019.md"' in rendered
    assert 'path="root-page-020.md"' not in rendered
    assert "Use load_wiki(action='list') to inspect root pages." in rendered


async def test_available_wiki_truncates_directories_at_40_with_notice() -> None:
    directories = [_directory(f"domain-{i:02d}", 1) for i in range(41)]
    with (
        patch.object(available_wiki_prompt, "count_wiki_pages", new=AsyncMock(return_value=41)),
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(return_value=directories),
        ),
    ):
        rendered = await available_wiki_prompt.render()

    assert '<top_level_directories limit="40" truncated="true">' in rendered
    assert 'name="domain-39"' in rendered
    assert 'name="domain-40"' not in rendered
    assert "Use load_wiki(action='list') to inspect the wiki root." in rendered
