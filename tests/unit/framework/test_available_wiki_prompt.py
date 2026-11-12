from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import pytest

from framework.context.tool_context import clear_context, set_tools
from framework.database.base import WikiDirectorySummaryData, WikiPageSummaryData
from framework.evals.context import eval_environment_prompt_catalog_scope
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import PromptBlockEmpty
from framework.prompts.catalog import build_prompt_block_catalog, default_prompt_block_ids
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
        bearer_token=None,
        tenant_id="t1",
        user_id=canonical_test_user_id("u1"),
        agent_id="agent-main",
    )
    set_tools(["load_wiki"])
    yield
    clear_context()


async def test_available_wiki_raises_empty_without_user_context() -> None:
    clear_context()
    with pytest.raises(PromptBlockEmpty):
        await available_wiki_prompt.render()


async def test_available_wiki_is_default_dynamic_prompt_block() -> None:
    catalog = build_prompt_block_catalog(agent_name="MainAgent", role=ExecutionType.AGENT)
    assert "available_wiki" in default_prompt_block_ids(catalog, agent_name="MainAgent")


async def test_available_wiki_skips_cache_when_load_wiki_unavailable() -> None:
    set_tools([])
    with pytest.raises(available_wiki_prompt.SkipPromptBlockCache):
        await available_wiki_prompt.render()


async def test_available_wiki_warm_enabled_cache_does_not_leak_when_tool_is_disabled(monkeypatch) -> None:
    from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_registry

    registration = prompt_block_registry.get_block("available_wiki")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)
    registered_builder = registration.builder
    assert registered_builder is not None
    monkeypatch.setitem(
        registered_builder.__globals__,
        "list_wiki_page_summaries",
        AsyncMock(return_value=[_summary("home.md")]),
    )
    monkeypatch.setitem(registered_builder.__globals__, "list_wiki_directory_summaries", AsyncMock(return_value=[]))
    with (
        patch.object(
            registry,
            "_distributed_cache_keys",
            new=AsyncMock(side_effect=lambda cache_keys: cache_keys),
        ),
    ):
        set_tools(None)
        preloaded = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools(["load_wiki"])
        enabled = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools([])
        disabled = await registry.build_blocks("MainAgent", names=["available_wiki"])

    assert preloaded == enabled
    assert "available_wiki" in enabled
    assert disabled == {}


async def test_available_wiki_scope_key_agrees_with_render_guard() -> None:
    """The cache key and the render guard read the same contextvar, so an
    enabled key must always pair with a render and a disabled key with a skip."""
    from framework.prompts.block_registry import prompt_block_registry

    reg = prompt_block_registry.get_block("available_wiki")
    assert reg is not None
    assert reg.scope_key is not None

    set_tools([])
    assert reg.scope_key() == "load_wiki:unavailable|eval-environment:live"
    with pytest.raises(available_wiki_prompt.SkipPromptBlockCache):
        await available_wiki_prompt.render()

    set_tools(["load_wiki"])
    assert reg.scope_key() == "load_wiki:available|eval-environment:live"
    with (
        patch.object(
            available_wiki_prompt,
            "list_wiki_page_summaries",
            new=AsyncMock(return_value=[_summary("home.md")]),
        ),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
    ):
        assert "<available_wiki>" in await available_wiki_prompt.render()


async def test_available_wiki_scope_key_separates_runtime_partitions(monkeypatch) -> None:
    """A warm prompt map from one location must not be reused in a sibling location."""
    from framework.prompts.block_registry import prompt_block_registry

    reg = prompt_block_registry.get_block("available_wiki")
    assert reg is not None
    assert reg.scope_key is not None

    downtown = "scope:v1:sha256:" + "a" * 64
    airport = "scope:v1:sha256:" + "b" * 64
    monkeypatch.setattr(available_wiki_prompt.wiki_service, "active_wiki_scope_partition", lambda: downtown)
    downtown_key = reg.scope_key()
    monkeypatch.setattr(available_wiki_prompt.wiki_service, "active_wiki_scope_partition", lambda: airport)
    airport_key = reg.scope_key()

    assert downtown in downtown_key
    assert airport in airport_key
    assert downtown_key != airport_key


async def test_available_wiki_raises_empty_when_no_pages() -> None:
    with (
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
        pytest.raises(PromptBlockEmpty),
    ):
        await available_wiki_prompt.render()


async def test_available_wiki_renders_map() -> None:
    with (
        patch.object(
            available_wiki_prompt,
            "list_wiki_page_summaries",
            new=AsyncMock(return_value=[_summary("home.md")]),
        ),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
    ):
        rendered = await available_wiki_prompt.render()

    assert "<top_level_directories />" in rendered
    assert '<page path="home.md" />' in rendered
    assert "<guidance>" not in rendered
    assert "action='" not in rendered
    assert "cursor" not in rendered


async def test_eval_environment_catalog_renders_environment_wiki_without_live_storage() -> None:
    with eval_environment_prompt_catalog_scope("generic"):
        rendered = await available_wiki_prompt.render()

    root = ElementTree.fromstring(rendered)
    assert root.tag == "available_wiki"
    assert [directory.attrib for directory in root.findall("top_level_directories/directory")] == [
        {"name": "projects", "pages": "2"},
        {"name": "security", "pages": "1"},
    ]
    assert list(root.find("root_pages")) == []


async def test_available_wiki_renders_directories_and_root_pages_only(monkeypatch) -> None:
    downtown = "scope:v1:sha256:" + "a" * 64
    monkeypatch.setattr(available_wiki_prompt.wiki_service, "active_wiki_scope_partition", lambda: downtown)
    summaries = [
        _summary("home.md"),
        _summary("projects/acme.md"),
        _summary("projects/zephyr.md"),
        _summary("topics/memory.md"),
    ]
    with (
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
        canonical_test_user_id("u1"),
        limit=available_wiki_prompt.MAX_ROOT_PAGE_QUERY_ROWS,
        partition=available_wiki_prompt.WikiScopePartition(downtown),
    )
    mock_directories.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        limit=available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORY_QUERY_ROWS,
        partition=available_wiki_prompt.WikiScopePartition(downtown),
    )
    assert '<directory name="projects" pages="2" />' in rendered
    assert '<directory name="topics" pages="1" />' in rendered
    assert '<page path="home.md"' in rendered
    assert '<page path="projects/acme.md"' not in rendered
    assert "updated_at=" not in rendered


async def test_available_wiki_truncates_root_pages_with_compact_signal() -> None:
    summaries = [_summary(f"root-page-{i:03d}.md") for i in range(available_wiki_prompt.MAX_ROOT_PAGES + 1)]
    with (
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=summaries)),
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(return_value=[]),
        ),
    ):
        rendered = await available_wiki_prompt.render()

    last_visible = available_wiki_prompt.MAX_ROOT_PAGES - 1
    assert f'path="root-page-{last_visible:03d}.md"' in rendered
    assert f'path="root-page-{available_wiki_prompt.MAX_ROOT_PAGES:03d}.md"' not in rendered
    assert "<more_available>true</more_available>" in rendered
    assert "cursor" not in rendered


async def test_available_wiki_truncates_directories_with_compact_signal() -> None:
    directories = [_directory(f"domain-{i:02d}", 1) for i in range(available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORIES + 1)]
    with (
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch.object(
            available_wiki_prompt,
            "list_wiki_directory_summaries",
            new=AsyncMock(return_value=directories),
        ),
    ):
        rendered = await available_wiki_prompt.render()

    last_visible = available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORIES - 1
    assert f'name="domain-{last_visible:02d}"' in rendered
    assert f'name="domain-{available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORIES:02d}"' not in rendered
    assert "<more_available>true</more_available>" in rendered
    assert "cursor" not in rendered


async def test_available_wiki_root_pages_render_in_stable_sorted_order() -> None:
    """Identical wiki state must produce identical bytes: the listing now rides
    the cached tenant-static system prefix, so any source ordering (environment
    mapping, a future query change) must not move the rendered bytes."""
    summaries = [_summary("zulu.md"), _summary("alpha.md"), _summary("mike.md")]
    with (
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=AsyncMock(return_value=summaries)),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
    ):
        rendered = await available_wiki_prompt.render()
    with (
        patch.object(
            available_wiki_prompt,
            "list_wiki_page_summaries",
            new=AsyncMock(return_value=list(reversed(summaries))),
        ),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
    ):
        reversed_rendered = await available_wiki_prompt.render()

    assert rendered == reversed_rendered
    assert rendered.index('path="alpha.md"') < rendered.index('path="mike.md"')
    assert rendered.index('path="mike.md"') < rendered.index('path="zulu.md"')


async def test_available_wiki_is_omitted_when_activated_execution_has_no_partition(monkeypatch) -> None:
    """Activated unscoped execution neither reads legacy pages nor shares the legacy cache key."""
    from framework.execution import runtime_partition
    from framework.prompts.block_registry import prompt_block_registry

    reg = prompt_block_registry.get_block("available_wiki")
    assert reg is not None
    assert reg.scope_key is not None
    legacy_key = reg.scope_key()
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    list_pages = AsyncMock(return_value=[_summary("legacy.md")])

    with (
        patch.object(available_wiki_prompt, "list_wiki_page_summaries", new=list_pages),
        patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new=AsyncMock(return_value=[])),
        pytest.raises(PromptBlockEmpty),
    ):
        await available_wiki_prompt.render()

    assert reg.scope_key() != legacy_key
    list_pages.assert_not_awaited()
