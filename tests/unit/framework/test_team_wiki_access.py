"""Team wiki access: the extension registration that enables it per agent, and who may change team pages."""

from __future__ import annotations

import pytest

from agentflow_core.bundled.prompts.dynamic.available_team_wiki.PROMPT import MAX_INDEX_ENTRIES, index_entries
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.extensions import register_agent_team_wiki
from agentflow_core.extensions.contributions import ExtensionContributionError, extension_contribution_registry
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.catalog import build_prompt_block_catalog, default_prompt_block_ids
from agentflow_core.wiki.team_access import (
    TeamWikiPermissionError,
    require_team_wiki_delete,
    require_team_wiki_write,
    wiki_author,
)
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.fixture(autouse=True)
def restored_registry():
    snapshot = extension_contribution_registry.snapshot()
    yield
    extension_contribution_registry.restore(snapshot)


@pytest.mark.parametrize(
    ("prefixes", "index_path", "message"),
    [
        (("runs",), "index.md", "must be wiki directories ending in '/'"),
        (("notes.md/",), "index.md", "must be wiki directories ending in '/'"),
        (("../runs/",), "index.md", "invalid service_write_prefixes entry '../runs/'"),
        (("runs/", "runs/"), "index.md", "repeats 'runs/'"),
        ("runs/", "index.md", "must be an iterable of directory prefixes"),
        ((), "index", "invalid index_path 'index'"),
    ],
)
def test_registration_rejects_paths_that_are_not_exact_wiki_locations(prefixes, index_path, message) -> None:
    """Fails when a registration accepts a prefix that is not a directory (so 'runs' would admit 'runsx/'), a
    traversal, a repeated prefix, a bare string, or an index that is not a page path."""
    with pytest.raises(ExtensionContributionError, match=message):
        register_agent_team_wiki("agent", service_write_prefixes=prefixes, index_path=index_path)
    assert extension_contribution_registry.team_wiki_agent("agent") is None


def test_registration_is_idempotent_and_refuses_a_second_different_one() -> None:
    """Fails when re-importing an extension cannot register the same access again, or when two registrations for one
    agent silently replace each other."""
    register_agent_team_wiki("agent", service_write_prefixes=("runs/", "logs/"))
    register_agent_team_wiki("agent", service_write_prefixes=("logs/", "runs/"))
    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_agent_team_wiki("agent", service_write_prefixes=("runs/",))
    access = extension_contribution_registry.team_wiki_agent("agent")
    assert access is not None
    assert (access.service_write_prefixes, access.index_path) == (("logs/", "runs/"), "index.md")


def test_people_change_team_pages_anywhere_and_services_only_under_their_prefixes() -> None:
    """Fails when a delegated person is limited like a service, a service writes outside (or beside) its prefixes or
    with no registration, a service deletes, or an author records the wrong kind or a run for a person."""
    register_agent_team_wiki("agent", service_write_prefixes=("runs/",))
    access = extension_contribution_registry.team_wiki_agent("agent")
    person = authenticated_principal_fixture(user_id="person", tenant_name="tenant-a")
    service = authenticated_principal_fixture(user_id="service", principal_type="machine", tenant_name="tenant-a")

    require_team_wiki_write(person, ("decisions/x.md",), access=None)
    require_team_wiki_delete(person)
    require_team_wiki_write(service, ("runs/a.md", "runs/nested/b.md"), access=access)
    for paths in (("runsx/a.md",), ("other/runs/a.md",), ("runs/a.md", "decisions/b.md")):
        with pytest.raises(TeamWikiPermissionError, match="only under runs/"):
            require_team_wiki_write(service, paths, access=access)
    with pytest.raises(TeamWikiPermissionError, match="Only people can change"):
        require_team_wiki_write(service, ("runs/a.md",), access=None)
    with pytest.raises(TeamWikiPermissionError, match="Only people can delete"):
        require_team_wiki_delete(service)

    assert (wiki_author(person, run_id="run-1").kind, wiki_author(person, run_id="run-1").run_id) == ("user", None)
    assert wiki_author(service, run_id="run-1").model_dump() == {
        "kind": "service",
        "id": service.user_id,
        "run_id": "run-1",
    }


def test_index_entries_keep_list_items_and_table_rows_up_to_the_cap() -> None:
    """Fails when the team index lists prose or table separators, does not shorten a long entry, or drops entries
    past the cap without saying more exist."""
    content = "\n".join(
        ["# Index", "Prose line", "1. First", "* Second", "|:---|---:|", "x" * 0, f"- {'y' * 300}"]
        + [f"- page-{n}.md" for n in range(MAX_INDEX_ENTRIES)]
    )
    entries, truncated = index_entries(content)
    assert entries[:3] == ["First", "Second", "y" * 199 + "…"]
    assert len(entries) == MAX_INDEX_ENTRIES and truncated
    assert index_entries("- one\n| a | b |\n| --- | --- |") == (["one", "| a | b |"], False)


def test_registration_adds_the_team_wiki_block_to_that_agents_defaults_only_when_the_block_exists(
    monkeypatch,
) -> None:
    """Fails when an agent registered for the team wiki does not get ``available_team_wiki`` by default, when another
    agent gets it, or when tenant setup's default composition fails because the block is not installed (bundled
    content switched off)."""
    register_agent_team_wiki("TeamAgent")

    def defaults(agent_name: str) -> list[str]:
        catalog = build_prompt_block_catalog(agent_name=agent_name, role=ExecutionType.SUB_AGENT)
        return default_prompt_block_ids(catalog, agent_name=agent_name)

    other = defaults("OtherAgent")
    assert "available_team_wiki" not in other
    team = defaults("TeamAgent")
    assert team.count("available_team_wiki") == 1
    assert [block_id for block_id in team if block_id != "available_team_wiki"] == other

    monkeypatch.delitem(prompt_block_registry._blocks, "available_team_wiki")
    assert defaults("TeamAgent") == other
