"""The ``available_wiki`` prompt block renders the user's wiki map from real PostgreSQL storage."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from xml.etree import ElementTree

import pytest
import sqlalchemy as sa

from agentflow_core.context.tool_context import clear_context, set_tools
from agentflow_core.database.connection import get_database
from agentflow_core.evals.context import eval_environment_prompt_catalog_scope
from agentflow_core.execution import runtime_partition
from agentflow_core.execution.runtime_partition import PersonalScopePartition, bound_scope_partition
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.prompts.block_registry import PromptBlockRegistry, prompt_block_registry
from agentflow_core.prompts.builtins.dynamic.available_wiki import PROMPT as available_wiki_prompt
from agentflow_core.prompts.catalog import build_prompt_block_catalog, default_prompt_block_ids
from agentflow_core.prompts.errors import PromptBlockEmpty, SkipPromptBlockCache
from agentflow_core.wiki import upsert_wiki_page
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_DOWNTOWN = PersonalScopePartition("scope:v1:sha256:" + "a" * 64)
_AIRPORT = PersonalScopePartition("scope:v1:sha256:" + "b" * 64)


@pytest.fixture
def user(processing_tenant: str) -> Iterator[str]:
    user_id = canonical_test_user_id(f"wiki-prompt-{uuid4().hex}")
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=user_id, agent_id="agent-main")
    set_tools(["load_wiki"])
    try:
        yield user_id
    finally:
        clear_context()


async def _seed(user_id: str, partition: PersonalScopePartition, *paths: str) -> None:
    for path in paths:
        await upsert_wiki_page(user_id, path, f"# {path}", partition=partition)


async def _render(partition: PersonalScopePartition) -> str:
    with bound_scope_partition(partition.scope_partition_key):
        return await available_wiki_prompt.render()


async def test_available_wiki_renders_the_partitions_directories_and_root_pages_only(user: str) -> None:
    await _seed(user, _DOWNTOWN, "zulu.md", "home.md", "projects/acme.md", "projects/zephyr.md", "topics/memory.md")
    await _seed(user, _AIRPORT, "airport-only.md", "hangar/plan.md")
    await _seed(user, PersonalScopePartition(None), "legacy-only.md")
    await _seed(canonical_test_user_id(f"other-{uuid4().hex}"), _DOWNTOWN, "other-user.md")

    rendered = await _render(_DOWNTOWN)

    assert rendered == (
        "<available_wiki>\n"
        "  <top_level_directories>\n"
        '    <directory name="projects" pages="2" />\n'
        '    <directory name="topics" pages="1" />\n'
        "  </top_level_directories>\n"
        "  <root_pages>\n"
        '    <page path="home.md" />\n'
        '    <page path="zulu.md" />\n'
        "  </root_pages>\n"
        "</available_wiki>"
    )


async def test_available_wiki_truncates_root_pages_and_directories_with_compact_signal(user: str) -> None:
    limit = available_wiki_prompt.MAX_ROOT_PAGES
    await _seed(user, _DOWNTOWN, *(f"root-{index:02d}.md" for index in range(limit + 1)))
    await _seed(user, _DOWNTOWN, *(f"domain-{index:02d}/page.md" for index in range(limit + 1)))

    root = ElementTree.fromstring(await _render(_DOWNTOWN))

    assert [page.attrib["path"] for page in root.findall("root_pages/page")] == [
        f"root-{index:02d}.md" for index in range(limit)
    ]
    assert [directory.attrib["name"] for directory in root.findall("top_level_directories/directory")] == [
        f"domain-{index:02d}" for index in range(available_wiki_prompt.MAX_TOP_LEVEL_DIRECTORIES)
    ]
    assert root.findtext("more_available") == "true"


async def test_available_wiki_is_empty_for_an_empty_partition(user: str) -> None:
    await _seed(user, _AIRPORT, "airport-only.md")

    with pytest.raises(PromptBlockEmpty):
        await _render(_DOWNTOWN)


async def test_available_wiki_tells_the_model_the_wiki_is_unavailable_when_storage_fails(
    owned_tenant: str,
) -> None:
    user_id = canonical_test_user_id(f"wiki-prompt-{uuid4().hex}")
    set_full_context_fixture(bearer_token=None, tenant_id=owned_tenant, user_id=user_id, agent_id="agent-main")
    set_tools(["load_wiki"])
    database = await get_database()
    try:
        await _seed(user_id, _DOWNTOWN, "home.md")
        async with database.async_session_factory() as session:
            await session.execute(sa.text("ALTER TABLE wiki_pages RENAME TO wiki_pages_unavailable"))
            await session.commit()

        with pytest.raises(SkipPromptBlockCache) as skipped:
            await _render(_DOWNTOWN)

        assert skipped.value.content == available_wiki_prompt.WIKI_UNAVAILABLE_NOTE
    finally:
        async with database.async_session_factory() as session:
            await session.execute(sa.text("ALTER TABLE IF EXISTS wiki_pages_unavailable RENAME TO wiki_pages"))
            await session.commit()
        clear_context()


async def test_available_wiki_keeps_strict_prompt_assembly_available_without_a_personal_partition(
    user: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(user, PersonalScopePartition(None), "legacy.md")
    registration = prompt_block_registry.get_block("available_wiki")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)

    with patch.object(registry, "_distributed_cache_keys", new=AsyncMock(side_effect=lambda keys: keys)):
        monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
        legacy = await registry.build_blocks("MainAgent", names=["available_wiki"], raise_on_error=True)
        assert '<page path="legacy.md" />' in legacy["available_wiki"]

        monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
        with (
            patch.object(available_wiki_prompt, "list_wiki_page_summaries", new_callable=AsyncMock) as pages,
            patch.object(available_wiki_prompt, "list_wiki_directory_summaries", new_callable=AsyncMock) as dirs,
        ):
            scoped = await registry.build_blocks("MainAgent", names=["available_wiki"], raise_on_error=True)

        assert scoped == {
            "available_wiki": (
                "<available_wiki>\n"
                "  <unavailable>Personal Wiki requires a verified account or HQ scope. "
                "Do not assume the user's wiki is empty.</unavailable>\n"
                "</available_wiki>"
            ),
        }
        pages.assert_not_awaited()
        dirs.assert_not_awaited()


async def test_available_wiki_propagates_errors_other_than_storage_and_partition(user: str) -> None:
    with (
        patch("agentflow_core.wiki_summaries.get_database", AsyncMock(side_effect=RuntimeError("defect"))),
        pytest.raises(RuntimeError, match="defect"),
    ):
        await _render(_DOWNTOWN)


async def test_available_wiki_scope_key_separates_partitions_and_tool_availability(user: str) -> None:
    await _seed(user, _DOWNTOWN, "office.md")
    await _seed(user, _AIRPORT, "hangar.md")
    registration = prompt_block_registry.get_block("available_wiki")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)

    with patch.object(registry, "_distributed_cache_keys", new=AsyncMock(side_effect=lambda keys: keys)):
        with bound_scope_partition(_DOWNTOWN.scope_partition_key):
            downtown = await registry.build_blocks("MainAgent", names=["available_wiki"])
        with bound_scope_partition(_AIRPORT.scope_partition_key):
            airport = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools([])
        disabled = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools(["load_wiki"])
        with bound_scope_partition(_DOWNTOWN.scope_partition_key):
            restored = await registry.build_blocks("MainAgent", names=["available_wiki"])

    assert [
        page.attrib["path"] for page in ElementTree.fromstring(downtown["available_wiki"]).findall("root_pages/page")
    ] == ["office.md"]
    assert [
        page.attrib["path"] for page in ElementTree.fromstring(airport["available_wiki"]).findall("root_pages/page")
    ] == ["hangar.md"]
    assert disabled == {}
    assert restored == downtown


async def test_available_wiki_warm_cache_does_not_leak_when_the_tool_is_disabled(user: str) -> None:
    await _seed(user, PersonalScopePartition(None), "home.md")
    registration = prompt_block_registry.get_block("available_wiki")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)

    with patch.object(registry, "_distributed_cache_keys", new=AsyncMock(side_effect=lambda cache_keys: cache_keys)):
        set_tools(None)
        preloaded = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools(["load_wiki"])
        enabled = await registry.build_blocks("MainAgent", names=["available_wiki"])
        set_tools([])
        disabled = await registry.build_blocks("MainAgent", names=["available_wiki"])

    assert preloaded == {}
    assert '<page path="home.md" />' in enabled["available_wiki"]
    assert disabled == {}


async def test_available_wiki_is_a_default_block_and_needs_a_user(user: str) -> None:
    catalog = build_prompt_block_catalog(agent_name="MainAgent", role=ExecutionType.AGENT)
    assert "available_wiki" in default_prompt_block_ids(catalog, agent_name="MainAgent")

    clear_context()
    with pytest.raises(PromptBlockEmpty):
        await available_wiki_prompt.render()


async def test_eval_environment_renders_the_environment_wiki_without_live_storage(user: str) -> None:
    with eval_environment_prompt_catalog_scope("generic"):
        rendered = await available_wiki_prompt.render()

    root = ElementTree.fromstring(rendered)
    assert [directory.attrib for directory in root.findall("top_level_directories/directory")] == [
        {"name": "projects", "pages": "2"},
        {"name": "security", "pages": "1"},
    ]
    assert list(root.find("root_pages")) == []
