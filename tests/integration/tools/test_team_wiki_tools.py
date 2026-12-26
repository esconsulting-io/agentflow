"""Integration contract for the tenant team wiki through the wiki tools (``scope="team"``) and ranked full-text search.

Tools run through ``Tool.run`` on the shared memory and wiki harness, as the agent an extension registered with
``register_agent_team_wiki`` (the process registry is restored after each test). Team rows are read back with SQL.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.wiki.wiki_tools import delete_wiki, edit_wiki, load_wiki, move_wiki, write_wiki
from agentflow_core.context.tool_context import clear_context, set_tools
from agentflow_core.database import wiki_store
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.prompts.block_registry import PromptContext
from agentflow_core.prompts.builtins.dynamic.available_team_wiki import PROMPT as team_prompt
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.workers.scheduled_job_handlers import handle_wiki_page_version_reaper
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error, tool_result

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TEAM_AGENT = "team-wiki-agent"
_PERSONAL_ONLY_AGENT = "personal-wiki-agent"


@pytest.fixture
def team_agent() -> Iterator[None]:
    snapshot = extension_contribution_registry.snapshot()
    extension_contribution_registry.register_agent_team_wiki(_TEAM_AGENT, service_write_prefixes=("runs/",))
    yield
    extension_contribution_registry.restore(snapshot)


def _service(tenant: Tenant) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id="team-wiki-service", principal_type="machine", tenant_name=tenant.name
    )


async def _team_rows(tenant: Tenant) -> list[dict[str, Any]]:
    return await tenant.sql(
        "SELECT owner_user_id, scope_partition_key, path, content, author_kind, author_id, author_run_id "
        "FROM wiki_pages WHERE owner_kind = 'tenant' ORDER BY path"
    )


async def _team_versions(tenant: Tenant) -> list[dict[str, Any]]:
    return await tenant.sql(
        "SELECT path, content, op, author_kind, author_id, author_run_id FROM wiki_page_versions "
        "WHERE owner_kind = 'tenant' ORDER BY recorded_at, id"
    )


def _updated_at(result: str) -> str:
    [line] = [line for line in result.splitlines() if line.startswith("updated_at: ")]
    return line.removeprefix("updated_at: ")


async def test_team_scope_is_refused_for_an_agent_no_extension_enabled(tenant: Tenant, team_agent: None) -> None:
    """Fails when an agent without a team wiki registration (or a call outside any agent) can read or write the team
    wiki, or when such a refusal leaves a team row behind."""
    for agent_name in (_PERSONAL_ONLY_AGENT, None):
        error = tool_error(
            await tenant.run(
                write_wiki, {"path": "decisions/pricing.md", "content": "x", "scope": "team"}, agent_name=agent_name
            )
        )
        assert error_summary(error) == (
            "TEAM_WIKI_NOT_ENABLED",
            "The team wiki is not enabled for this agent; nothing was read or written. Use scope='personal'.",
            False,
        )
    assert await _team_rows(tenant) == []


async def test_team_pages_are_shared_by_every_member_and_apart_from_personal_pages(
    tenant: Tenant, team_agent: None
) -> None:
    """Fails when a team page is stored under the writer's personal wiki, another member cannot read or edit it, a
    personal page at the same path is affected, or a change does not record who wrote the content it keeps."""
    personal = tool_result(
        await tenant.run(write_wiki, {"path": "decisions/pricing.md", "content": "Mine"}, agent_name=_TEAM_AGENT)
    )
    created = tool_result(
        await tenant.run(
            write_wiki,
            {"path": "decisions/pricing.md", "content": "Team pricing v1", "scope": "team"},
            agent_name=_TEAM_AGENT,
        )
    )
    assert "decisions/pricing.md" in created
    assert await _team_rows(tenant) == [
        {
            "owner_user_id": "tenant",
            "scope_partition_key": "wiki:unpartitioned:v1",
            "path": "decisions/pricing.md",
            "content": "Team pricing v1",
            "author_kind": "user",
            "author_id": tenant.user_id,
            "author_run_id": None,
        }
    ]

    read = tool_result(
        await tenant.run(
            load_wiki,
            {"action": "read", "path": "decisions/pricing.md", "scope": "team"},
            user_id=tenant.other_user_id,
            agent_name=_TEAM_AGENT,
            conversation_id=None,
        )
    )
    assert read.endswith("\n\nTeam pricing v1")
    other_personal = tool_error(
        await tenant.run(
            load_wiki,
            {"action": "read", "path": "decisions/pricing.md"},
            user_id=tenant.other_user_id,
            agent_name=_TEAM_AGENT,
            conversation_id=None,
        )
    )
    assert other_personal["error_type"] == "WIKI_PAGE_NOT_FOUND"

    tool_result(
        await tenant.run(
            edit_wiki,
            {
                "path": "decisions/pricing.md",
                "old_text": "v1",
                "new_text": "v2",
                "expected_updated_at": _updated_at(read),
                "scope": "team",
            },
            user_id=tenant.other_user_id,
            agent_name=_TEAM_AGENT,
        )
    )
    [team_page] = await _team_rows(tenant)
    assert (team_page["content"], team_page["author_id"]) == ("Team pricing v2", tenant.other_user_id)
    # The version keeps the replaced content with the author of that content, not the editor.
    assert await _team_versions(tenant) == [
        {
            "path": "decisions/pricing.md",
            "content": "Team pricing v1",
            "op": "edited",
            "author_kind": "user",
            "author_id": tenant.user_id,
            "author_run_id": None,
        }
    ]
    mine = await tenant.page("decisions/pricing.md")
    assert mine is not None and mine["content"] == "Mine" and personal


async def test_the_service_principal_writes_only_under_its_prefixes_and_never_deletes(
    tenant: Tenant, team_agent: None
) -> None:
    """Fails when a non-human caller writes or moves a team page outside the registered prefixes, deletes one, or
    writes one without recording itself and the run as the author; or when a person cannot delete one."""
    service = _service(tenant)
    as_service: dict[str, Any] = {"user_id": service.user_id, "auth_principal": service, "agent_name": _TEAM_AGENT}

    written = tool_result(
        await tenant.run(write_wiki, {"path": "runs/today.md", "content": "Run log", "scope": "team"}, **as_service)
    )
    [row] = await _team_rows(tenant)
    assert (row["path"], row["author_kind"], row["author_id"]) == ("runs/today.md", "service", service.user_id)
    assert row["author_run_id"] and row["author_run_id"].startswith("memory-wiki-call")

    outside = tool_error(
        await tenant.run(write_wiki, {"path": "decisions/x.md", "content": "No", "scope": "team"}, **as_service)
    )
    assert error_summary(outside) == (
        "PERMISSION_DENIED",
        "The service principal may change team wiki pages only under runs/; decisions/x.md is outside. "
        "Nothing was changed.",
        False,
    )
    moved_out = tool_error(
        await tenant.run(
            move_wiki,
            {
                "source_path": "runs/today.md",
                "destination_path": "decisions/today.md",
                "expected_updated_at": _updated_at(written),
                "scope": "team",
            },
            **as_service,
        )
    )
    assert moved_out["error_type"] == "PERMISSION_DENIED"

    # A service principal never passes delete's approval gate; even an agent that waives approval cannot delete.
    refused = tool_error(
        await tenant.run(
            delete_wiki,
            {"path": "runs/today.md", "expected_updated_at": _updated_at(written), "scope": "team"},
            conversation_id=None,
            agent_approval_opt_out=True,
            **as_service,
        )
    )
    assert error_summary(refused) == (
        "PERMISSION_DENIED",
        "Only people can delete team wiki pages. Nothing was deleted.",
        False,
    )
    assert [row["path"] for row in await _team_rows(tenant)] == ["runs/today.md"]

    person_conversation = await tenant.create_conversation()
    deleted = tool_result(
        await tenant.run(
            delete_wiki,
            {"path": "runs/today.md", "expected_updated_at": _updated_at(written), "scope": "team"},
            conversation_id=person_conversation,
            approval=ApprovalStatus.APPROVED,
            agent_name=_TEAM_AGENT,
        )
    )
    assert deleted.startswith("Team wiki page deleted: runs/today.md")
    assert await _team_rows(tenant) == []
    [trashed] = await _team_versions(tenant)
    assert (trashed["op"], trashed["author_kind"], trashed["author_id"]) == ("deleted", "service", service.user_id)


async def test_fulltext_search_ranks_pages_and_continues_by_keyset(tenant: Tenant) -> None:
    """Fails when full-text search does not rank the page whose path and lines hold the query words first, returns a
    line without a query word or a page with an excluded word, or a cursor skips or repeats a match across pages."""
    await tenant.seed_page("pricing/renewal.md", "Renewal pricing for Acme\nOther line\nPricing table renewal")
    await tenant.seed_page("notes/misc.md", "Pricing notes\nunrelated\nrenewal soon")
    await tenant.seed_page("notes/draft.md", "renewal pricing draft")
    await tenant.seed_page("notes/other.md", "nothing to see")
    expected = [
        "- pricing/renewal.md (path match)",
        "- pricing/renewal.md:1: Renewal pricing for Acme",
        "- pricing/renewal.md:3: Pricing table renewal",
        "- notes/misc.md:1: Pricing notes",
        "- notes/misc.md:3: renewal soon",
    ]
    query = {"action": "search", "query": "renewal pricing -draft", "mode": "fulltext"}

    whole = tool_result(await tenant.run(load_wiki, query))
    assert whole.splitlines() == ["matches:", *expected, "has_more: false", "next_cursor: null"]

    collected: list[str] = []
    cursor: str | None = None
    for _ in range(3):
        arguments = {**query, "limit": 2, **({"cursor": cursor} if cursor else {})}
        lines = tool_result(await tenant.run(load_wiki, arguments)).splitlines()
        collected.extend(line for line in lines if line.startswith("- "))
        [next_line] = [line for line in lines if line.startswith("next_cursor: ")]
        cursor = None if next_line == "next_cursor: null" else next_line.removeprefix("next_cursor: ")
    assert collected == expected and cursor is None

    # The default substring mode is unchanged: exact text in path order, with no word exclusion.
    substring = tool_result(await tenant.run(load_wiki, {"action": "search", "query": "renewal pricing"}))
    assert substring.splitlines()[1:3] == [
        "- notes/draft.md:1: renewal pricing draft",
        "- pricing/renewal.md:1: Renewal pricing for Acme",
    ]


async def _wiki_statements(tenant: Tenant, arguments: dict[str, Any]) -> tuple[str, int]:
    """Run ``load_wiki`` and count the SQL statements it sent to the wiki tables."""
    statements: list[str] = []

    def count(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if "wiki_pages" in statement or "wiki_page_versions" in statement:
            statements.append(statement)

    async with tenant_context(tenant.name):
        engine = (await get_database()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        result = tool_result(await tenant.run(load_wiki, arguments, conversation_id=None))
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    return result, len(statements)


async def test_fulltext_search_is_one_statement_however_many_pages_match(tenant: Tenant) -> None:
    """Fails when full-text search reads pages or lines with a statement per page or per match (N+1), so its round
    trips grow with the number of matching pages."""
    arguments = {"action": "search", "query": "renewal", "mode": "fulltext", "limit": 50}
    await tenant.seed_page("one.md", "renewal")
    few, few_statements = await _wiki_statements(tenant, arguments)
    for n in range(40):
        await tenant.seed_page(f"many/page-{n:02d}.md", "renewal\nrenewal again")
    many, many_statements = await _wiki_statements(tenant, arguments)
    assert (few.count("\n- "), many.count("\n- ")) == (1, 50)
    assert few_statements == many_statements == 1


async def test_team_history_keeps_its_own_cap_and_retention(
    tenant: Tenant, team_agent: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when team page history is capped or purged with the personal limits (5 edits, 30 days) instead of the
    team ones, or the reaper purges a team version inside the team window."""
    monkeypatch.setattr(wiki_store, "WIKI_TEAM_EDIT_VERSIONS_PER_PAGE", 7)
    current = tool_result(
        await tenant.run(write_wiki, {"path": "log.md", "content": "rev 0", "scope": "team"}, agent_name=_TEAM_AGENT)
    )
    for revision in range(1, 10):
        current = tool_result(
            await tenant.run(
                write_wiki,
                {
                    "path": "log.md",
                    "content": f"rev {revision}",
                    "expected_updated_at": _updated_at(current),
                    "scope": "team",
                },
                agent_name=_TEAM_AGENT,
            )
        )
    assert [row["content"] for row in await _team_versions(tenant)] == [f"rev {n}" for n in range(2, 9)]

    await tenant.sql(
        "UPDATE wiki_page_versions SET recorded_at = now() - interval '200 days' "
        "WHERE owner_kind = 'tenant' AND content = 'rev 2' RETURNING id"
    )
    await tenant.sql(
        "UPDATE wiki_page_versions SET recorded_at = now() - interval '400 days' "
        "WHERE owner_kind = 'tenant' AND content = 'rev 3' RETURNING id"
    )
    async with tenant_context(tenant.name):
        purged = await handle_wiki_page_version_reaper(tenant.name, {})
    assert purged == {
        "deleted_versions": 1,
        "retention_days": 30,
        "team_retention_days": 365,
    }
    assert [row["content"] for row in await _team_versions(tenant)] == ["rev 2", *[f"rev {n}" for n in range(4, 9)]]


async def _render_team_block(tenant: Tenant, agent_name: str) -> str:
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        set_tools(["load_wiki"])
        try:
            return await team_prompt.render(PromptContext(agent_name=agent_name, tenant_id=tenant.name))
        finally:
            clear_context()


async def test_team_prompt_block_lists_the_registered_index_or_maps_the_team_wiki(
    tenant: Tenant, team_agent: None
) -> None:
    """Fails when the team block renders for an agent without team access, ignores the registered index page, lists a
    table separator or non-entry line from it, or shows nothing for a team wiki without that page."""
    for path in ("runs/a.md", "runs/b.md", "guide.md"):
        tool_result(
            await tenant.run(write_wiki, {"path": path, "content": path, "scope": "team"}, agent_name=_TEAM_AGENT)
        )
    with pytest.raises(PromptBlockEmpty):
        await _render_team_block(tenant, _PERSONAL_ONLY_AGENT)
    usage = (
        "  <usage>Pages shared by everyone in this workspace. Read and change them with the wiki tools and "
        'scope="team"; search them with load_wiki action="search" mode="fulltext".</usage>'
    )
    assert await _render_team_block(tenant, _TEAM_AGENT) == "\n".join(
        [
            "<available_team_wiki>",
            usage,
            "  <top_level_directories>",
            '    <directory name="runs" pages="2" />',
            "  </top_level_directories>",
            "  <root_pages>",
            '    <page path="guide.md" />',
            "  </root_pages>",
            "</available_team_wiki>",
        ]
    )

    index = "\n".join(
        ["# Team index", "Intro line", "- [Guide](guide.md) <start here>", "| Page | Owner |", "| --- | --- |"]
        + ["| runs/a.md | ops |"]
    )
    tool_result(
        await tenant.run(write_wiki, {"path": "index.md", "content": index, "scope": "team"}, agent_name=_TEAM_AGENT)
    )
    assert await _render_team_block(tenant, _TEAM_AGENT) == "\n".join(
        [
            "<available_team_wiki>",
            usage,
            '  <index path="index.md">',
            "    <entry>[Guide](guide.md) &lt;start here&gt;</entry>",
            "    <entry>| Page | Owner |</entry>",
            "    <entry>| runs/a.md | ops |</entry>",
            "  </index>",
            "</available_team_wiki>",
        ]
    )
