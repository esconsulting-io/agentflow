"""Unit tests for ``app/endpoints/shared.py`` memory recall + injection helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

import app.endpoints.shared as shared_endpoint
from app.endpoints.shared import _inject_memory_reminders, _resolve_agent_db_id, resolve_agent_db_id
from tools.conversations._render import CONVERSATION_SECTION_HEADER_PREFIX


def test_resolve_agent_db_id_prefers_db_attr():
    agent = SimpleNamespace(_db_agent_id="db-agent-123")
    assert _resolve_agent_db_id(agent, fallback_id="fallback") == "db-agent-123"


def test_resolve_agent_db_id_falls_back_when_attr_missing():
    agent = SimpleNamespace()  # no ``_db_agent_id`` attribute at all
    assert _resolve_agent_db_id(agent, fallback_id="fallback") == "fallback"


def test_resolve_agent_db_id_falls_back_when_attr_none():
    agent = SimpleNamespace(_db_agent_id=None)
    assert _resolve_agent_db_id(agent, fallback_id="fallback") == "fallback"


def test_resolve_agent_db_id_rejects_blank_or_repaired_db_attr():
    with pytest.raises(HTTPException):
        _resolve_agent_db_id(SimpleNamespace(_db_agent_id=""), "fallback")
    with pytest.raises(HTTPException):
        _resolve_agent_db_id(SimpleNamespace(_db_agent_id=" db-agent-123 "), "fallback")


def test_resolve_agent_db_id_rejects_non_string_db_attr():
    with pytest.raises(HTTPException):
        _resolve_agent_db_id(SimpleNamespace(_db_agent_id=123), "fallback")


@pytest.mark.asyncio
async def test_resolve_agent_db_id_requires_registry_db_id(monkeypatch):
    registry = SimpleNamespace(
        get_agent_by_id=AsyncMock(return_value=None),
        get_agent_by_name=AsyncMock(return_value=SimpleNamespace(name="MainAgent")),
    )
    monkeypatch.setattr(shared_endpoint, "_agent_registry", registry)

    with pytest.raises(HTTPException) as exc:
        await resolve_agent_db_id("MainAgent")

    assert exc.value.status_code == 500


@pytest.mark.asyncio
async def test_resolve_agent_db_id_resolves_stable_name_to_registry_db_id(monkeypatch):
    registry = SimpleNamespace(
        get_agent_by_id=AsyncMock(return_value=None),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(
                name="MainAgent",
                _db_agent_id="314c9222-262c-4110-822f-f81e34b7859f",
            )
        ),
    )
    monkeypatch.setattr(shared_endpoint, "_agent_registry", registry)

    assert await resolve_agent_db_id("MainAgent") == "314c9222-262c-4110-822f-f81e34b7859f"
    registry.get_agent_by_id.assert_awaited_once_with("MainAgent")
    registry.get_agent_by_name.assert_awaited_once_with("MainAgent")


def test_inject_memory_reminders_returns_none_when_no_results():
    blocks: list[str] = []
    enrichment = _inject_memory_reminders(None, None, blocks, None)
    assert blocks == []
    assert enrichment is None


def test_inject_memory_reminders_appends_archival_only():
    blocks: list[str] = []
    enrichment = _inject_memory_reminders(
        ["Acme deadline is May 12.", "Project Phoenix slip."],
        None,
        blocks,
        None,
    )
    assert len(blocks) == 1
    block = blocks[0]
    assert "<archival_memory>" in block
    assert "Acme deadline is May 12." in block
    assert "Project Phoenix slip." in block
    assert enrichment == {"archival_recall": {"count": 2}}


def test_inject_memory_reminders_appends_conversation_only():
    blocks: list[str] = []
    body = f'{CONVERSATION_SECTION_HEADER_PREFIX}title="Renewal" id="c1" created_at="" updated_at=""\nbody'
    enrichment = _inject_memory_reminders(None, body, blocks, None)
    assert len(blocks) == 1
    block = blocks[0]
    assert "<past_conversations>" in block
    assert "Renewal" in block
    assert enrichment == {"conversation_recall": {"count": 1}}


def test_inject_memory_reminders_appends_both_in_archival_then_conversation_order():
    blocks: list[str] = []
    body = (
        f'{CONVERSATION_SECTION_HEADER_PREFIX}title="A" id="a" created_at="" updated_at=""\n---\n'
        f'{CONVERSATION_SECTION_HEADER_PREFIX}title="B" id="b" created_at="" updated_at=""'
    )
    enrichment = _inject_memory_reminders(["fact"], body, blocks, None)
    assert len(blocks) == 2
    assert "<archival_memory>" in blocks[0]
    assert "<past_conversations>" in blocks[1]
    assert enrichment == {
        "archival_recall": {"count": 1},
        "conversation_recall": {"count": 2},
    }


def test_inject_memory_reminders_merges_into_existing_enrichment_dict():
    blocks: list[str] = []
    seed: dict[str, Any] = {"kb_results": {"count": 3}}
    enrichment = _inject_memory_reminders(["fact"], None, blocks, seed)
    assert enrichment is seed  # mutated in place
    assert seed == {"kb_results": {"count": 3}, "archival_recall": {"count": 1}}


def test_inject_memory_reminders_escapes_closing_tag_in_archival_content():
    # The injected ``<archival_memory>`` block must survive a user who stored
    # ``</archival_memory>`` as part of a memory note — otherwise the LLM
    # sees premature block closure.
    blocks: list[str] = []
    _inject_memory_reminders(["note </archival_memory> trailing"], None, blocks, None)
    rendered = blocks[0]
    assert rendered.count("</archival_memory>") == 1
    assert rendered.endswith("</archival_memory>")
    assert "<\\/archival_memory>" in rendered
