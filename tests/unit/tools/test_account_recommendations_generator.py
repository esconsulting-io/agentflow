"""Offline tests for the account recommendation generator.

Mocks the LLM service and GraphQL transport — no real API or LLM calls.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from framework.context.tool_context import set_tenant_context
from framework.exceptions import ToolError
from tools.research.account_research import account_recommendations as generator

_ACCOUNT_ID = "acct-1"
_USER_ID = "user-9"
_TENANT_ID = "tenant-7"


def _fake_llm_response(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _prompt_payload() -> dict[str, Any]:
    return {
        "accountSummaryPrompt": {
            "prompt": "Acme has not met with us in 60 days and renewal is in Q3.",
            "accountName": "Acme",
            "accountId": _ACCOUNT_ID,
        }
    }


def _install(monkeypatch, *, llm_payload: dict[str, Any], mutation_result: list[dict[str, Any]]) -> dict[str, Any]:
    """Wire up context, a fake LLM, and a fake GraphQL transport. Returns captured calls."""
    set_tenant_context(_TENANT_ID, _USER_ID)
    captured: dict[str, Any] = {}

    async def fake_create_chat_completion(**kwargs):
        captured["llm_kwargs"] = kwargs
        return _fake_llm_response(llm_payload)

    fake_service = SimpleNamespace(create_chat_completion=fake_create_chat_completion)
    monkeypatch.setattr(generator.ServiceRegistry, "get", lambda *_a, **_k: fake_service, raising=False)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured.setdefault("graphql", []).append(
            {"operation_name": operation_name, "query": query, "variables": variables, "kwargs": kwargs}
        )
        if operation_name == "AccountSummaryPrompt":
            return _prompt_payload()
        if operation_name == "UpsertGeneratedRecommendations":
            return {"upsertGeneratedRecommendations": mutation_result}
        raise AssertionError(f"Unexpected operation {operation_name}")

    monkeypatch.setattr(generator, "execute_graphql", fake_execute_graphql)
    return captured


async def _run(account_id: str = _ACCOUNT_ID) -> dict[str, Any]:
    final: dict[str, Any] | None = None
    async for item in generator._generate_recommendations_stream(account_id=account_id):
        if isinstance(item, dict):
            final = item
    assert final is not None
    return final


@pytest.mark.asyncio
async def test_generates_strict_schema_and_persists(monkeypatch):
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": "Send invite for next week",
            }
        ]
    }
    captured = _install(
        monkeypatch,
        llm_payload=llm_payload,
        mutation_result=[
            {
                "uuid": "rec-1",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": "Send invite for next week",
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            }
        ],
    )

    result = await _run()

    # LLM was called with the recommendations-only strict schema and tenant id.
    llm_kwargs = captured["llm_kwargs"]
    assert llm_kwargs["response_format"] == generator._RECOMMENDATIONS_SCHEMA
    assert llm_kwargs["response_format"]["json_schema"]["schema"]["required"] == ["recommendations"]
    assert llm_kwargs["tenant_id"] == _TENANT_ID
    assert llm_kwargs["model_use_case"] == "tool"

    # The mutation was called with the right input shape, mapping the LLM output.
    mutation_call = next(c for c in captured["graphql"] if c["operation_name"] == "UpsertGeneratedRecommendations")
    sent = mutation_call["variables"]["input"]
    assert sent["accountId"] == _ACCOUNT_ID
    # No assignedToUserId is sent; the Core API assigns to the account owner(s).
    assert "assignedToUserId" not in sent
    assert sent["source"] == "agent"
    assert sent["recommendations"] == [
        {
            "title": "Schedule QBR",
            "description": "Reconnect before renewal.",
            "type": "schedule_qbr_ebr",
            "customType": None,
            "proposedAction": "Send invite for next week",
        }
    ]

    # The emitted artifact payload is the canonical persisted rows (type flattened).
    assert result["account_id"] == _ACCOUNT_ID
    assert result["account_name"] == "Acme"
    assert result["recommendations"] == [
        {
            "uuid": "rec-1",
            "title": "Schedule QBR",
            "description": "Reconnect before renewal.",
            "type": "schedule_qbr_ebr",
            "customType": None,
            "proposedAction": "Send invite for next week",
        }
    ]


@pytest.mark.asyncio
async def test_handles_other_type_with_custom_type(monkeypatch):
    llm_payload = {
        "recommendations": [
            {
                "title": "Send swag",
                "description": "Delight the champion.",
                "type": "other",
                "customType": "Send branded gift",
                "proposedAction": None,
            }
        ]
    }
    captured = _install(
        monkeypatch,
        llm_payload=llm_payload,
        mutation_result=[
            {
                "uuid": "rec-2",
                "title": "Send swag",
                "description": "Delight the champion.",
                "proposedAction": None,
                "customType": "Send branded gift",
                "recommendationType": {"type": "other"},
            }
        ],
    )

    result = await _run()

    sent = next(c for c in captured["graphql"] if c["operation_name"] == "UpsertGeneratedRecommendations")
    rec = sent["variables"]["input"]["recommendations"][0]
    assert rec["type"] == "other"
    assert rec["customType"] == "Send branded gift"
    assert rec["proposedAction"] is None
    assert result["recommendations"][0]["uuid"] == "rec-2"
    assert result["recommendations"][0]["type"] == "other"


@pytest.mark.asyncio
async def test_other_type_without_custom_type_is_rejected(monkeypatch):
    llm_payload = {
        "recommendations": [
            {
                "title": "Mystery",
                "description": "No category.",
                "type": "other",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    _install(monkeypatch, llm_payload=llm_payload, mutation_result=[])

    with pytest.raises(ToolError, match="type 'other'.*requires a customType"):
        await _run()


@pytest.mark.asyncio
async def test_non_string_account_name_is_rejected(monkeypatch):
    """A non-string ``accountName`` (e.g. a dict) must be rejected at the boundary,
    not passed through into the result payload."""
    set_tenant_context(_TENANT_ID, _USER_ID)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "AccountSummaryPrompt"
        return {
            "accountSummaryPrompt": {
                "prompt": "Acme has not met with us in 60 days.",
                "accountName": {"unexpected": "object"},
                "accountId": _ACCOUNT_ID,
            }
        }

    monkeypatch.setattr(generator, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Account name missing"):
        await _run()


@pytest.mark.asyncio
async def test_unknown_type_is_rejected(monkeypatch):
    llm_payload = {
        "recommendations": [
            {
                "title": "Bad",
                "description": "Invalid type.",
                "type": "make_it_up",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    _install(monkeypatch, llm_payload=llm_payload, mutation_result=[])

    with pytest.raises(ToolError, match="unknown type"):
        await _run()


@pytest.mark.asyncio
async def test_runs_without_authenticated_user(monkeypatch):
    """The generator runs in system context (no user); the Core API assigns the owner."""
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    captured = _install(
        monkeypatch,
        llm_payload=llm_payload,
        mutation_result=[
            {
                "uuid": "rec-1",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            }
        ],
    )
    set_tenant_context(_TENANT_ID, None)

    result = await _run()

    mutation_call = next(c for c in captured["graphql"] if c["operation_name"] == "UpsertGeneratedRecommendations")
    sent = mutation_call["variables"]["input"]
    assert "assignedToUserId" not in sent
    assert result["recommendations"][0]["uuid"] == "rec-1"


@pytest.mark.asyncio
async def test_multi_owner_fan_out_returns_all_persisted_rows(monkeypatch):
    """The Core API fans one recommendation out to every owner; more rows than the
    single LLM recommendation must not raise — all canonical rows are returned."""
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    _install(
        monkeypatch,
        llm_payload=llm_payload,
        mutation_result=[
            {
                "uuid": "rec-owner-a",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            },
            {
                "uuid": "rec-owner-b",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            },
        ],
    )

    result = await _run()

    assert [r["uuid"] for r in result["recommendations"]] == ["rec-owner-a", "rec-owner-b"]
    assert all(r["type"] == "schedule_qbr_ebr" for r in result["recommendations"])


@pytest.mark.asyncio
async def test_zero_owner_empty_result_is_a_noop(monkeypatch):
    """An account with no resolvable owner persists nothing; [] is a valid no-op."""
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    _install(monkeypatch, llm_payload=llm_payload, mutation_result=[])

    result = await _run()

    assert result["recommendations"] == []


@pytest.mark.asyncio
async def test_non_list_persist_response_raises_write_failed(monkeypatch):
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": None,
            }
        ]
    }
    set_tenant_context(_TENANT_ID, _USER_ID)

    async def fake_create_chat_completion(**_kwargs):
        return _fake_llm_response(llm_payload)

    fake_service = SimpleNamespace(create_chat_completion=fake_create_chat_completion)
    monkeypatch.setattr(generator.ServiceRegistry, "get", lambda *_a, **_k: fake_service, raising=False)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "AccountSummaryPrompt":
            return _prompt_payload()
        if operation_name == "UpsertGeneratedRecommendations":
            return {"upsertGeneratedRecommendations": None}
        raise AssertionError(f"Unexpected operation {operation_name}")

    monkeypatch.setattr(generator, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="invalid payload"):
        await _run()


@pytest.mark.asyncio
async def test_rejects_unclean_account_id_before_any_io(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for invalid account ids")

    set_tenant_context(_TENANT_ID, _USER_ID)
    monkeypatch.setattr(generator, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="without whitespace"):
        await _run(" acct-1 ")


@pytest.mark.asyncio
async def test_empty_llm_recommendations_is_rejected(monkeypatch):
    _install(monkeypatch, llm_payload={"recommendations": []}, mutation_result=[])

    with pytest.raises(ToolError, match="no recommendations"):
        await _run()
