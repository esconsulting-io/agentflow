from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.execution.runtime_partition import PersonalScopePartition
from framework.wiki import sleep_time_curator
from framework.wiki.sleep_time_curator import (
    MAX_WIKI_CURATOR_EXCERPT_CHARS,
    MAX_WIKI_CURATOR_PATHS,
    WIKI_DECISION_SCHEMA,
    _select_relevant_page_excerpt,
    run_sleep_time_wiki_curation,
)
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


def _llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _wiki_summary(path: str, size_chars: int = 100) -> SimpleNamespace:
    return SimpleNamespace(path=path, size_chars=size_chars)


def _wiki_page(content: str = "# Existing", updated_at: str = "2026-05-24T12:00:00") -> SimpleNamespace:
    return SimpleNamespace(content=content, updated_at=updated_at)


def test_wiki_decision_schema_is_one_page_only() -> None:
    schema = WIKI_DECISION_SCHEMA["json_schema"]["schema"]
    assert schema["properties"]["action"]["enum"] == ["none", "create", "update"]
    assert schema["properties"]["confidence"]["enum"] == ["low", "medium", "high"]
    assert set(schema["required"]) == {"action", "path", "confidence"}
    assert schema["additionalProperties"] is False


def test_large_excerpt_never_spills_into_following_markdown_section() -> None:
    first_section = "# Historical notes\n\n" + ("archived context. " * 800) + "\nZETA-DECISION"
    content = f"{first_section}\n\n# Next section\n\nMust stay outside the excerpt."

    excerpt = _select_relevant_page_excerpt(content, "Review ZETA-DECISION")

    assert len(excerpt) <= MAX_WIKI_CURATOR_EXCERPT_CHARS
    assert "ZETA-DECISION" in excerpt
    assert "# Next section" not in excerpt
    assert "Must stay outside the excerpt" not in excerpt


def test_small_page_is_supplied_in_full_for_update_reconciliation() -> None:
    content = "# First section\n\nInitial context.\n\n# Last section\n\nUnrelated tail."

    excerpt = _select_relevant_page_excerpt(content, "Update this project's current terms")

    assert excerpt == content


@pytest.mark.asyncio
async def test_wiki_curation_creates_one_high_confidence_page(monkeypatch) -> None:
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "create",
                    "path": "projects/acme.md",
                    "confidence": "high",
                }
            ),
            _llm_response({"unchanged": False, "content": "# Acme\n\nDecision: use the new onboarding policy."}),
        ]
    )
    upsert_mock = AsyncMock()
    relevant_mock = AsyncMock(return_value=[])
    get_page_mock = AsyncMock(return_value=None)
    outcomes: list[str] = []
    partition = "scope:v1:sha256:" + "d" * 64

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=relevant_mock),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=get_page_mock),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
        patch(
            "framework.services.conversation_service.ConversationService.add_system_event_part",
            new=AsyncMock(),
        ) as event_mock,
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-1",
            user_id="u1",
            conversation_text="user: stable acme policy",
            outcome=outcomes.append,
            scope_partition_key=partition,
        )

    explicit_partition = PersonalScopePartition(partition)
    relevant_mock.assert_awaited_once_with(
        "u1",
        "user: stable acme policy",
        limit=MAX_WIKI_CURATOR_PATHS,
        partition=explicit_partition,
    )
    get_page_mock.assert_awaited_once_with("u1", "projects/acme.md", partition=explicit_partition)
    upsert_mock.assert_awaited_once_with(
        "u1",
        "projects/acme.md",
        "# Acme\n\nDecision: use the new onboarding policy.",
        expected_updated_at=None,
        maintenance_claim=None,
        partition=explicit_partition,
    )
    event_mock.assert_awaited_once()
    event_kwargs = event_mock.await_args.kwargs
    assert event_kwargs["conversation_id"] == "conv-1"
    assert event_kwargs["part_id"].startswith("wiki_update_")
    assert event_kwargs["extra_metadata"] == {
        "trigger_type": "wiki_update",
        "trigger_display": "Created Wiki page projects/acme.md",
        "show_in_timeline": True,
        "show_in_history": True,
        "system_event_version": 1,
        "wiki_path": "projects/acme.md",
        "wiki_action": "create",
        "internal_action": {
            "type": "open_wiki_page",
            "label": "Open Wiki page",
            "path": "projects/acme.md",
        },
    }
    assert "<wiki_updated" in event_kwargs["content"]
    assert 'path="projects/acme.md"' in event_kwargs["content"]
    assert outcomes == ["wiki_updated"]


@pytest.mark.asyncio
async def test_wiki_curation_preserves_create_content_bytes(monkeypatch) -> None:
    exact_content = "\n# Acme\n\nDecision: preserve surrounding newlines.\n"
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "create",
                    "path": "projects/acme.md",
                    "confidence": "high",
                }
            ),
            _llm_response({"unchanged": False, "content": exact_content}),
        ]
    )
    upsert_mock = AsyncMock()

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=None)),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
        patch(
            "framework.services.conversation_service.ConversationService.add_system_event_part",
            new=AsyncMock(),
        ),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-exact-content",
            user_id="u1",
            conversation_text="A durable Acme decision was finalized.",
            scope_partition_key=None,
            outcome=lambda *_a, **_k: None,
        )

    assert upsert_mock.await_args.args[2] == exact_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_payload",
    [
        {"action": "create", "path": "projects/acme.md", "confidence": 7},
        {
            "action": "create",
            "path": "projects/acme.md",
            "confidence": "high",
            "unexpected": True,
        },
    ],
)
async def test_wiki_curation_rejects_malformed_decision_output(monkeypatch, malformed_payload: dict) -> None:
    llm_mock = AsyncMock(return_value=_llm_response(malformed_payload))
    get_page_mock = AsyncMock()
    outcomes: list[tuple[str, dict]] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=get_page_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-malformed",
            user_id="u1",
            conversation_text="Durable decision.",
            scope_partition_key=None,
            outcome=lambda name, **fields: outcomes.append((name, fields)),
        )

    get_page_mock.assert_not_awaited()
    assert outcomes[0][0] == "wiki_skipped_error"


@pytest.mark.asyncio
async def test_wiki_curation_rejects_malformed_create_output(monkeypatch) -> None:
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "create",
                    "path": "projects/acme.md",
                    "confidence": "high",
                }
            ),
            _llm_response({"unchanged": False, "content": 42}),
        ]
    )
    upsert_mock = AsyncMock()
    outcomes: list[tuple[str, dict]] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=None)),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-malformed-create",
            user_id="u1",
            conversation_text="Durable decision.",
            scope_partition_key=None,
            outcome=lambda name, **fields: outcomes.append((name, fields)),
        )

    upsert_mock.assert_not_awaited()
    assert outcomes[0][0] == "wiki_skipped_error"


@pytest.mark.asyncio
async def test_wiki_curation_updates_existing_page_with_cas(monkeypatch) -> None:
    partition = "scope:v1:sha256:" + "c" * 64
    current_content = (
        "# Orion\n\n"
        "## Current deal terms\n"
        "Escrow: $5 million. Maximum consideration: $32 million.\n\n"
        "## Board minutes\n"
        "2026-11-01 preliminary proposal: $6 million escrow, pending definitive terms."
    )
    current = _wiki_page(current_content, updated_at="2026-11-05T12:00:00")
    updated_content = (
        "# Orion\n\n"
        "## Current deal terms (as of 2026-11-06)\n"
        "Escrow: $4 million. Maximum consideration: $31 million.\n\n"
        "## Superseded terms\n"
        "The 2026-11-06 CFO update supersedes the definitive term sheet's $5 million escrow / $32 million cap; "
        "those terms had already superseded the 2026-11-01 preliminary $6 million escrow proposal."
    )
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "update",
                    "path": "projects/orion.md",
                    "confidence": "high",
                }
            ),
            _llm_response(
                {
                    "unchanged": False,
                    "old_text": current_content,
                    "new_text": updated_content,
                }
            ),
        ]
    )
    list_mock = AsyncMock(return_value=[_wiki_summary("projects/orion.md")])
    get_mock = AsyncMock(return_value=current)
    edit_mock = AsyncMock()

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch(
            "framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries",
            new=list_mock,
        ),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=get_mock),
        patch("framework.wiki.sleep_time_curator.edit_wiki_page", new=edit_mock),
        patch(
            "framework.services.conversation_service.ConversationService.add_system_event_part",
            new=AsyncMock(),
        ),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-1",
            user_id="u1",
            conversation_text=(
                "user: Project Orion CFO update dated 2026-11-06 supersedes the prior $5 million escrow with $4 "
                "million and sets the maximum consideration at $31 million."
            ),
            scope_partition_key=partition,
            outcome=lambda *_a, **_k: None,
        )

    update_prompt = llm_mock.await_args_list[1].kwargs["messages"][0]["content"]
    assert current_content in update_prompt
    edit_mock.assert_awaited_once_with(
        "u1",
        "projects/orion.md",
        current_content,
        updated_content,
        expected_updated_at="2026-11-05T12:00:00",
        maintenance_claim=None,
        partition=PersonalScopePartition(partition),
    )
    list_mock.assert_awaited_once_with(
        "u1",
        "user: Project Orion CFO update dated 2026-11-06 supersedes the prior $5 million escrow with $4 "
        "million and sets the maximum consideration at $31 million.",
        limit=sleep_time_curator.MAX_WIKI_CURATOR_PATHS,
        partition=PersonalScopePartition(partition),
    )
    get_mock.assert_awaited_once_with(
        "u1",
        "projects/orion.md",
        partition=PersonalScopePartition(partition),
    )


@pytest.mark.asyncio
async def test_wiki_curation_skips_low_confidence_without_reading_or_writing(monkeypatch) -> None:
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "action": "create",
                "path": "projects/acme.md",
                "confidence": "medium",
            }
        )
    )
    get_page_mock = AsyncMock()
    upsert_mock = AsyncMock()
    outcomes: list[str] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=get_page_mock),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-1",
            user_id="u1",
            conversation_text="user: maybe",
            scope_partition_key=None,
            outcome=outcomes.append,
        )

    get_page_mock.assert_not_awaited()
    upsert_mock.assert_not_awaited()
    assert outcomes == ["wiki_skipped_low_confidence"]


@pytest.mark.asyncio
async def test_wiki_curation_updates_relevant_section_of_large_page(monkeypatch) -> None:
    current = _wiki_page(
        "# Historical notes\n\n" + ("Archived context. " * 1200) + "\n\n# Zeta launch\n\nStatus: legacy."
    )
    assert len(current.content) > sleep_time_curator.MAX_WIKI_CURATOR_EXCERPT_CHARS
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "update",
                    "path": "projects/zeta.md",
                    "confidence": "high",
                }
            ),
            _llm_response(
                {
                    "unchanged": False,
                    "old_text": "Status: legacy.",
                    "new_text": "Status: approved for launch on 2026-07-20.",
                }
            ),
        ]
    )
    edit_mock = AsyncMock()

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch(
            "framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries",
            new=AsyncMock(return_value=[_wiki_summary("projects/zeta.md", len(current.content))]),
        ),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=current)),
        patch("framework.wiki.sleep_time_curator.edit_wiki_page", new=edit_mock),
        patch(
            "framework.services.conversation_service.ConversationService.add_system_event_part",
            new=AsyncMock(),
        ),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-large",
            user_id="u1",
            conversation_text="The Zeta launch is approved for 2026-07-20.",
            scope_partition_key=None,
            outcome=lambda *_a, **_k: None,
        )

    edit_mock.assert_awaited_once()
    update_prompt = llm_mock.await_args_list[1].kwargs["messages"][0]["content"]
    assert "# Zeta launch" in update_prompt
    assert "Archived context." not in update_prompt


@pytest.mark.asyncio
async def test_wiki_curation_skips_patch_when_old_text_is_duplicated(monkeypatch) -> None:
    current = _wiki_page("# First\n\nShared launch status.\n\n# Second\n\nShared launch status.")
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "update",
                    "path": "projects/launch.md",
                    "confidence": "high",
                }
            ),
            _llm_response(
                {
                    "unchanged": False,
                    "old_text": "Shared launch status.",
                    "new_text": "Shared launch status is approved.",
                }
            ),
        ]
    )
    edit_mock = AsyncMock()
    outcomes: list[tuple[str, dict]] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch(
            "framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries",
            new=AsyncMock(return_value=[_wiki_summary("projects/launch.md")]),
        ),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=current)),
        patch("framework.wiki.sleep_time_curator.edit_wiki_page", new=edit_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-duplicate",
            user_id="u1",
            conversation_text="The shared launch status changed.",
            scope_partition_key=None,
            outcome=lambda name, **fields: outcomes.append((name, fields)),
        )

    edit_mock.assert_not_awaited()
    assert outcomes == [("wiki_skipped_ambiguous_patch", {"occurrences": 2})]


@pytest.mark.asyncio
async def test_wiki_curation_skips_empty_replacement(monkeypatch) -> None:
    current = _wiki_page("# Launch\n\nStatus: pending.")
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "update",
                    "path": "projects/launch.md",
                    "confidence": "high",
                }
            ),
            _llm_response(
                {
                    "unchanged": False,
                    "old_text": "Status: pending.",
                    "new_text": "",
                }
            ),
        ]
    )
    edit_mock = AsyncMock()
    outcomes: list[str] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch(
            "framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries",
            new=AsyncMock(return_value=[_wiki_summary("projects/launch.md")]),
        ),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=current)),
        patch("framework.wiki.sleep_time_curator.edit_wiki_page", new=edit_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-empty-replacement",
            user_id="u1",
            conversation_text="Update the launch status.",
            scope_partition_key=None,
            outcome=outcomes.append,
        )

    edit_mock.assert_not_awaited()
    assert outcomes == ["wiki_skipped_malformed_patch"]


@pytest.mark.parametrize("action", ["create", "update"])
async def test_empty_content_response_is_not_completed_as_unchanged(monkeypatch, action):
    llm = AsyncMock(
        side_effect=[
            _llm_response({"action": action, "path": "projects/acme.md", "confidence": "high"}),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None))]),
        ]
    )
    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    monkeypatch.setattr(sleep_time_curator, "list_relevant_wiki_page_summaries", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        sleep_time_curator, "get_wiki_page", AsyncMock(return_value=None if action == "create" else _wiki_page())
    )
    monkeypatch.setattr(
        "framework.services.service_registry.ServiceRegistry.get",
        lambda *_args: SimpleNamespace(create_chat_completion=llm),
    )
    write = AsyncMock()
    monkeypatch.setattr(sleep_time_curator, "upsert_wiki_page", write)
    monkeypatch.setattr(sleep_time_curator, "edit_wiki_page", write)
    outcomes = []
    await run_sleep_time_wiki_curation(
        conversation_id="conv",
        user_id="u1",
        conversation_text="a decision",
        scope_partition_key=None,
        outcome=outcomes.append,
    )
    assert outcomes == ["wiki_skipped_empty_response"]
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_wiki_curation_propagates_failure_before_provider_dispatch(monkeypatch) -> None:
    monkeypatch.setattr(
        sleep_time_curator,
        "list_relevant_wiki_page_summaries",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )
    outcomes: list[str] = []
    provider_dispatches: list[None] = []

    with pytest.raises(RuntimeError, match="database unavailable"):
        await run_sleep_time_wiki_curation(
            conversation_id="conv",
            user_id="u1",
            conversation_text="a decision",
            scope_partition_key=None,
            outcome=outcomes.append,
            on_provider_dispatch=lambda: provider_dispatches.append(None),
        )

    assert outcomes == []
    assert provider_dispatches == []


@pytest.mark.asyncio
async def test_wiki_curation_attributes_spend_to_main_agent(monkeypatch) -> None:
    from config.settings import MAIN_AGENT_NAME
    from framework.context.tool_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name

    observed: list[tuple[str | None, str | None]] = []
    responses = [
        _llm_response({"action": "create", "path": "projects/acme.md", "confidence": "high"}),
        _llm_response({"unchanged": False, "content": "# Acme\n\nDecision: use the new policy."}),
    ]

    async def _llm(**_kwargs):
        observed.append((get_agent_name(), get_agent_id()))
        return responses[len(observed) - 1]

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_relevant_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=None)),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=AsyncMock()),
        patch("framework.services.conversation_service.ConversationService.add_system_event_part", new=AsyncMock()),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=_llm)
        set_agent_id("leaked-id")
        set_agent_name("LeakedAgent")
        await run_sleep_time_wiki_curation(
            conversation_id="conv-1",
            user_id="u1",
            conversation_text="user: stable acme policy",
            scope_partition_key=None,
            outcome=lambda *_args, **_kwargs: None,
        )

    assert observed == [(MAIN_AGENT_NAME, None), (MAIN_AGENT_NAME, None)]
    assert (get_agent_name(), get_agent_id()) == ("LeakedAgent", "leaked-id")
