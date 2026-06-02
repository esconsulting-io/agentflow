from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.wiki import sleep_time_curator
from framework.wiki.sleep_time_curator import WIKI_DECISION_SCHEMA, run_sleep_time_wiki_curation

pytestmark = pytest.mark.unit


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
    assert set(schema["required"]) == {"action", "path", "confidence", "reason"}
    assert schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_wiki_curation_creates_one_high_confidence_page(monkeypatch) -> None:
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "create",
                    "path": "projects/acme.md",
                    "confidence": "high",
                    "reason": "stable project policy",
                }
            ),
            _llm_response({"unchanged": False, "content": "# Acme\n\nDecision: use the new onboarding policy."}),
        ]
    )
    upsert_mock = AsyncMock()
    outcomes: list[str] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=None)),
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
        )

    upsert_mock.assert_awaited_once_with(
        "u1",
        "projects/acme.md",
        "# Acme\n\nDecision: use the new onboarding policy.",
        expected_updated_at=None,
    )
    event_mock.assert_awaited_once()
    event_kwargs = event_mock.await_args.kwargs
    assert event_kwargs["conversation_id"] == "conv-1"
    assert event_kwargs["part_id"].startswith("wiki_update_")
    assert event_kwargs["extra_metadata"] == {
        "trigger_type": "wiki_update",
        "trigger_display": "Created Wiki page projects/acme.md",
        "show_in_timeline": True,
        "wiki_path": "projects/acme.md",
        "wiki_action": "create",
    }
    assert "<wiki_updated" in event_kwargs["content"]
    assert 'path="projects/acme.md"' in event_kwargs["content"]
    assert outcomes == ["wiki_updated"]


@pytest.mark.asyncio
async def test_wiki_curation_updates_existing_page_with_cas(monkeypatch) -> None:
    current = _wiki_page("# Acme\n\nOld note.", updated_at="2026-05-24T12:00:00")
    llm_mock = AsyncMock(
        side_effect=[
            _llm_response(
                {
                    "action": "update",
                    "path": "projects/acme.md",
                    "confidence": "high",
                    "reason": "same durable topic",
                }
            ),
            _llm_response({"unchanged": False, "content": "# Acme\n\nOld note.\n\nDecision: expand pilot."}),
        ]
    )
    upsert_mock = AsyncMock()

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch(
            "framework.wiki.sleep_time_curator.list_wiki_page_summaries",
            new=AsyncMock(return_value=[_wiki_summary("projects/acme.md")]),
        ),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=AsyncMock(return_value=current)),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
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
            conversation_text="user: expand pilot",
            outcome=lambda *_a, **_k: None,
        )

    upsert_mock.assert_awaited_once()
    assert upsert_mock.await_args.kwargs["expected_updated_at"] == "2026-05-24T12:00:00"


@pytest.mark.asyncio
async def test_wiki_curation_skips_low_confidence_without_reading_or_writing(monkeypatch) -> None:
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "action": "create",
                "path": "projects/acme.md",
                "confidence": "medium",
                "reason": "possibly useful",
            }
        )
    )
    get_page_mock = AsyncMock()
    upsert_mock = AsyncMock()
    outcomes: list[str] = []

    monkeypatch.setattr(sleep_time_curator, "get_tenant_id", lambda: "tenant-1")
    with (
        patch("framework.wiki.sleep_time_curator.list_wiki_page_summaries", new=AsyncMock(return_value=[])),
        patch("framework.wiki.sleep_time_curator.get_wiki_page", new=get_page_mock),
        patch("framework.wiki.sleep_time_curator.upsert_wiki_page", new=upsert_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        await run_sleep_time_wiki_curation(
            conversation_id="conv-1",
            user_id="u1",
            conversation_text="user: maybe",
            outcome=outcomes.append,
        )

    get_page_mock.assert_not_awaited()
    upsert_mock.assert_not_awaited()
    assert outcomes == ["wiki_skipped_low_confidence"]
