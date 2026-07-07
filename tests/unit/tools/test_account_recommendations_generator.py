"""Offline tests for the account recommendation generator.

Mocks the LLM service and GraphQL transport — no real API or LLM calls.
"""

from __future__ import annotations

from datetime import datetime, timezone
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
    """Wire up context, a fake LLM, and a fake GraphQL transport. Returns captured calls.

    The freshness-gate field IO is stubbed: reads return a cache miss (None) so
    generation always runs, and writes are captured. Tests exercising the gate
    override ``read_account_field`` to return a fresh payload.
    """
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

    async def fake_read_account_field(account_id, field_name, **_kwargs):
        return None

    async def fake_write_account_field(account_id, field_name, value, **_kwargs):
        captured.setdefault("field_writes", []).append({"field": field_name, "value": value})

    monkeypatch.setattr(generator, "read_account_field", fake_read_account_field)
    monkeypatch.setattr(generator, "write_account_field", fake_write_account_field)
    return captured


async def _run(account_id: str = _ACCOUNT_ID, *, force_refresh: bool = False) -> dict[str, Any]:
    final: dict[str, Any] | None = None
    async for item in generator._generate_recommendations_stream(account_id=account_id, force_refresh=force_refresh):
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
    assert "model_" + "use_case" not in llm_kwargs

    # The mutation was called with the right input shape, mapping the LLM output.
    prompt_call = next(c for c in captured["graphql"] if c["operation_name"] == "AccountSummaryPrompt")
    assert prompt_call["kwargs"] == {
        "tool_name": "generate_account_recommendations",
        "prefer_internal_auth": True,
    }

    mutation_call = next(c for c in captured["graphql"] if c["operation_name"] == "UpsertGeneratedRecommendations")
    assert mutation_call["kwargs"] == {
        "tool_name": "generate_account_recommendations",
        "prefer_internal_auth": True,
    }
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
async def test_prompt_graphql_failure_is_logged_redacted_and_wrapped(monkeypatch):
    set_tenant_context(_TENANT_ID, _USER_ID)
    secret = "sk-testsecret1234567890"
    captured_logs: list[dict[str, Any]] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "AccountSummaryPrompt"
        assert kwargs == {
            "tool_name": "generate_account_recommendations",
            "prefer_internal_auth": True,
        }
        raise RuntimeError(f"Core GraphQL failed with token={secret}")

    def fake_log_error(message, **kwargs):
        captured_logs.append({"message": message, **kwargs})

    monkeypatch.setattr(generator, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(generator.logger, "error", fake_log_error)

    with pytest.raises(ToolError) as exc_info:
        await _run(force_refresh=True)

    assert exc_info.value.error_type == "READ_FAILED"
    assert "Failed to load account context for recommendations" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    assert captured_logs == [
        {
            "message": "GraphQL operation failed while generating account recommendations",
            "event": "account_recommendations.graphql_failed",
            "data": {
                "operation_name": "AccountSummaryPrompt",
                "account_id": _ACCOUNT_ID,
                "error": "Core GraphQL failed with token=[REDACTED]",
            },
        }
    ]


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
async def test_multi_owner_fan_out_collapses_to_unique_recommendations(monkeypatch):
    """The Core API fans one recommendation out to every owner. The chat surface
    must show one row per logical recommendation, not owners × recommendations, so
    the per-owner copies are collapsed to the first occurrence (stable uuid)."""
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

    assert [r["uuid"] for r in result["recommendations"]] == ["rec-owner-a"]
    assert result["recommendations"][0]["type"] == "schedule_qbr_ebr"


@pytest.mark.asyncio
async def test_distinct_recommendations_survive_dedup(monkeypatch):
    """Dedup keys on content, so genuinely different recommendations fanned out to
    the same owners are all preserved — only identical copies collapse."""
    llm_payload = {
        "recommendations": [
            {
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "type": "schedule_qbr_ebr",
                "customType": None,
                "proposedAction": None,
            },
            {
                "title": "Expand reach",
                "description": "Engage more contacts.",
                "type": "get_wider",
                "customType": None,
                "proposedAction": None,
            },
        ]
    }
    _install(
        monkeypatch,
        llm_payload=llm_payload,
        mutation_result=[
            {
                "uuid": "qbr-owner-a",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            },
            {
                "uuid": "qbr-owner-b",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            },
            {
                "uuid": "wider-owner-a",
                "title": "Expand reach",
                "description": "Engage more contacts.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "get_wider"},
            },
            {
                "uuid": "wider-owner-b",
                "title": "Expand reach",
                "description": "Engage more contacts.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "get_wider"},
            },
        ],
    )

    result = await _run()

    assert [r["uuid"] for r in result["recommendations"]] == ["qbr-owner-a", "wider-owner-a"]
    assert [r["type"] for r in result["recommendations"]] == ["schedule_qbr_ebr", "get_wider"]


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
async def test_empty_llm_recommendations_is_a_success(monkeypatch):
    """A thin account where the model grounds no action clears prior generated rows."""
    captured = _install(monkeypatch, llm_payload={"recommendations": []}, mutation_result=[])

    result = await _run()

    assert result["recommendations"] == []
    assert result["account_id"] == _ACCOUNT_ID
    assert result["account_name"] == "Acme"
    mutation_call = next(c for c in captured["graphql"] if c["operation_name"] == "UpsertGeneratedRecommendations")
    assert mutation_call["variables"]["input"]["recommendations"] == []
    # The empty outcome is still cached so the gate skips re-running a thin account.
    written_fields = {w["field"] for w in captured.get("field_writes", [])}
    assert "account_recommendations" in written_fields
    assert "account_recommendations_generated_at" in written_fields


@pytest.mark.asyncio
async def test_non_list_recommendations_is_rejected(monkeypatch):
    _install(monkeypatch, llm_payload={"recommendations": "nope"}, mutation_result=[])

    with pytest.raises(ToolError, match="non-list recommendations"):
        await _run()


@pytest.mark.asyncio
async def test_freshness_gate_skips_regeneration_when_cached(monkeypatch):
    """A fresh cached payload short-circuits the LLM + upsert entirely."""
    captured = _install(
        monkeypatch,
        llm_payload={"recommendations": []},
        mutation_result=[],
    )

    cached_payload = {
        "account_id": _ACCOUNT_ID,
        "account_name": "Acme",
        "recommendations": [{"uuid": "rec-cached", "title": "Schedule QBR", "type": "schedule_qbr_ebr"}],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    async def fresh_read(account_id, field_name, **_kwargs):
        if field_name == "account_recommendations":
            return json.dumps(cached_payload)
        if field_name == "account_recommendations_generated_at":
            return cached_payload["generated_at"]
        raise AssertionError(f"Unexpected field {field_name}")

    monkeypatch.setattr(generator, "read_account_field", fresh_read)

    result = await _run()

    assert result["cached"] is True
    assert result["recommendations"] == cached_payload["recommendations"]
    # No LLM call and no GraphQL prompt/upsert ran.
    assert "llm_kwargs" not in captured
    assert "graphql" not in captured


@pytest.mark.asyncio
async def test_corrupt_cached_payload_triggers_regeneration(monkeypatch):
    """A cached payload whose items aren't objects is a cache miss, not a silent hit."""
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
                "uuid": "rec-fresh",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            }
        ],
    )

    # Cached payload whose recommendations list contains a non-object item.
    cached_payload = {
        "account_id": _ACCOUNT_ID,
        "account_name": "Acme",
        "recommendations": ["not-a-recommendation-object"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    async def corrupt_read(account_id, field_name, **_kwargs):
        if field_name == "account_recommendations":
            return json.dumps(cached_payload)
        if field_name == "account_recommendations_generated_at":
            return cached_payload["generated_at"]
        raise AssertionError(f"Unexpected field {field_name}")

    monkeypatch.setattr(generator, "read_account_field", corrupt_read)

    result = await _run()

    # The corrupt cache was rejected, so a fresh generation ran.
    assert result.get("cached") is not True
    assert "llm_kwargs" in captured
    assert [r["uuid"] for r in result["recommendations"]] == ["rec-fresh"]


@pytest.mark.asyncio
async def test_force_refresh_ignores_fresh_cache(monkeypatch):
    """force_refresh regenerates even when a fresh cache exists."""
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
                "uuid": "rec-fresh",
                "title": "Schedule QBR",
                "description": "Reconnect before renewal.",
                "proposedAction": None,
                "customType": None,
                "recommendationType": {"type": "schedule_qbr_ebr"},
            }
        ],
    )

    async def fresh_read(account_id, field_name, **_kwargs):
        return json.dumps(
            {
                "account_id": _ACCOUNT_ID,
                "account_name": "Acme",
                "recommendations": [{"uuid": "rec-stale", "title": "Old", "type": "other"}],
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    monkeypatch.setattr(generator, "read_account_field", fresh_read)

    result = await _run(force_refresh=True)

    assert result.get("cached") is not True
    assert [r["uuid"] for r in result["recommendations"]] == ["rec-fresh"]
    assert any(c["operation_name"] == "UpsertGeneratedRecommendations" for c in captured["graphql"])
