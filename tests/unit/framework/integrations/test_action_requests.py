"""Characterization tests for ``offer_integrations``: gating, validation, rate limits and the persisted offer.

Fakes stand in for the database session, the integration state resolver and the audit log, so the query order,
the refusals and the returned offer are pinned without a database.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agentflow_core.exceptions import ToolError
from agentflow_core.integrations import action_requests
from agentflow_core.integrations.action_requests import offer_integrations

pytestmark = [pytest.mark.asyncio]

_USER = "auth0|user-1"


def _state(entry_id: str, state: str, *, service: str = "crm", display_name: str = "Acme CRM") -> Any:
    entry = SimpleNamespace(entry_id=entry_id, service=service, display_name=display_name)
    return SimpleNamespace(
        entry=entry,
        entry_id=entry_id,
        display_name=display_name,
        state=state,
        to_wire=lambda: {"entry_id": entry_id, "state": state},
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def mappings(self) -> _Result:
        return self

    def one(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value


class _Session:
    def __init__(self, history: dict[str, Any], user_seq: int | None) -> None:
        self.results = [_Result(history), _Result(user_seq)]
        self.executions: list[tuple[str, dict[str, Any]]] = []
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        self.executions.append((" ".join(str(statement).split()), params))
        return self.results[len(self.executions) - 1]

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1

    @asynccontextmanager
    async def begin(self) -> Any:
        # An owned transaction commits on clean exit and rolls back (no commit) on raise.
        yield self
        await self.commit()


def _principal(**overrides: Any) -> Any:
    fields = {
        "principal_kind": "human",
        "user_id": _USER,
        "tenant_name": "tenant-a",
        "runtime_budget_context": SimpleNamespace(model_dump=lambda **_kwargs: {"budget": "ctx"}),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _runtime(*, interactive: bool = True, automated: bool = False, unattended: bool = False) -> Any:
    return SimpleNamespace(
        conversation=SimpleNamespace(conversation_id="conv-1"),
        identity=SimpleNamespace(agent_id="agent-1", user_id=_USER),
        execution=SimpleNamespace(root_call_id="root-1", call_id="call-1"),
        client=SimpleNamespace(interactive=interactive, automated=automated, goal_unattended=unattended),
    )


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    h = SimpleNamespace(
        session=_Session({"same_turn": False, "proactive": False, "last_states": {}}, 7),
        states=[_state("crm.acme", "needs_connection"), _state("crm.other", "ready", display_name="Other")],
        locks=AsyncMock(),
        audit=AsyncMock(),
        attention=AsyncMock(),
    )

    @asynccontextmanager
    async def _session_factory():
        yield h.session

    async def _get_database() -> Any:
        return SimpleNamespace(async_session_factory=_session_factory)

    async def _resolve(_session: Any, **kwargs: Any) -> list[Any]:
        h.resolve_kwargs = kwargs
        return h.states

    monkeypatch.setattr(action_requests, "get_database", _get_database)
    monkeypatch.setattr(action_requests, "acquire_locks", h.locks)
    monkeypatch.setattr(action_requests, "resolve_integration_states", _resolve)
    monkeypatch.setattr(action_requests, "record_audit_event_in_session", h.audit)
    monkeypatch.setattr(action_requests, "record_unattended_integration_attention", h.attention)
    monkeypatch.setattr(action_requests, "runtime_model_policy_overlay", lambda _principal: None)
    monkeypatch.setattr(action_requests.RuntimeScopeSnapshot, "capture", lambda _principal: None)
    return h


async def _offer(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "principal": _principal(),
        "runtime": _runtime(),
        "entry_ids": ["crm.acme", "crm.other"],
        "topic": "customer records",
        "trigger": "user_asked",
        "origin": "suggestion",
    }
    kwargs.update(overrides)
    return await offer_integrations(**kwargs)


async def test_offer_persists_audits_and_returns_the_card(harness: SimpleNamespace) -> None:
    offer = await _offer(origin="tool_failure")

    assert offer.result == {
        "status": "offered",
        "offered": [{"entry_id": "crm.acme", "state": "needs_connection"}],
        "message": "Card shown. Access requires the user's action. After connecting, finish the original request.",
    }
    payload = cast(dict[str, Any], offer.payload)
    assert payload["id"].startswith("ia_")
    assert {key: value for key, value in payload.items() if key != "id"} == {
        "type": "integration_action",
        "origin": "tool_failure",
        "topic": "customer records",
        "trigger": "user_asked",
        "conversation_id": "conv-1",
        "call_id": "call-1",
        "agent_id": "agent-1",
        "entries": [{"entry_id": "crm.acme", "state": "needs_connection"}],
    }
    harness.locks.assert_awaited_once_with(harness.session, ["integration-suggestion:conv-1"])
    assert harness.resolve_kwargs["include_installed_alternatives"] is True
    sqls = [sql for sql, _ in harness.session.executions]
    assert sqls[0].startswith("SELECT EXISTS ( SELECT 1 FROM integration_action_requests")
    assert sqls[1].startswith("SELECT max(part.seq) FROM conversation_parts AS part")
    assert harness.session.executions[0][1] == {
        "conversation_id": "conv-1",
        "root_call_id": "root-1",
        "origin": "tool_failure",
        "user_id": _USER,
        "entry_ids": ["crm.acme", "crm.other"],
    }
    (row,) = harness.session.added
    assert row.original_user_seq == 7
    assert row.action_context == {
        "model_policy_overlay": None,
        "runtime_scope_snapshot": None,
        "budget_context": {"budget": "ctx"},
    }
    assert harness.audit.await_args.kwargs["action"] == "integration.suggestion_offered"
    assert harness.audit.await_args.kwargs["after"] == {
        "entry_ids": ["crm.acme"],
        "origin": "tool_failure",
        "trigger": "user_asked",
    }
    assert harness.session.commits == 1
    harness.attention.assert_not_awaited()


@pytest.mark.parametrize(
    ("history", "trigger", "message"),
    [
        ({"same_turn": True, "proactive": False}, "user_asked", "An integration card was already shown this turn."),
        (
            {"same_turn": False, "proactive": True},
            "proactive",
            "A proactive integration suggestion was already shown in this conversation.",
        ),
    ],
)
async def test_repeat_card_is_rate_limited_without_writes(
    harness: SimpleNamespace, history: dict[str, Any], trigger: str, message: str
) -> None:
    harness.session = _Session({**history, "last_states": {}}, 7)

    offer = await _offer(trigger=trigger)

    assert offer.payload is None
    assert offer.result == {"status": "rate_limited", "message": message}
    assert len(harness.session.executions) == 1
    assert harness.session.added == []


@pytest.mark.parametrize(
    ("last_states", "status", "message"),
    [
        ({}, "ready", "Use the available tools."),
        ({"crm.acme": "needs_connection"}, "ready", "Use the available tools."),
    ],
)
async def test_nothing_new_to_offer_points_at_ready_tools(
    harness: SimpleNamespace, last_states: dict[str, str], status: str, message: str
) -> None:
    harness.states = [_state("crm.other", "ready", display_name="Other")]
    if last_states:
        harness.states.append(_state("crm.acme", "needs_connection"))
    harness.session = _Session({"same_turn": False, "proactive": False, "last_states": last_states}, 7)

    offer = await _offer()

    assert offer.result == {"status": status, "ready": ["crm.other"], "message": message}
    assert len(harness.session.executions) == 1
    assert harness.session.added == []


async def test_already_offered_when_nothing_is_ready(harness: SimpleNamespace) -> None:
    harness.states = [_state("crm.acme", "needs_connection")]
    harness.session = _Session(
        {"same_turn": False, "proactive": False, "last_states": {"crm.acme": "needs_connection"}}, 7
    )

    offer = await _offer()

    assert offer.result == {
        "status": "already_offered",
        "ready": [],
        "message": "These integrations were already offered.",
    }


async def test_unattended_human_run_records_attention_then_refuses(harness: SimpleNamespace) -> None:
    with pytest.raises(ToolError) as excinfo:
        await _offer(runtime=_runtime(automated=True), origin="tool_failure")

    assert excinfo.value.error_type == "INTEGRATION_SUGGESTION_UNAVAILABLE"
    assert harness.attention.await_args.kwargs["include_installed_alternatives"] is True
    harness.locks.assert_not_awaited()


@pytest.mark.parametrize(
    "principal_overrides",
    [{"principal_kind": "service"}, {"user_id": "someone-else"}, {"runtime_budget_context": None}],
)
async def test_non_interactive_caller_is_refused_without_attention(
    harness: SimpleNamespace, principal_overrides: dict[str, Any]
) -> None:
    with pytest.raises(ToolError):
        await _offer(principal=_principal(**principal_overrides))

    harness.attention.assert_not_awaited()
    harness.locks.assert_not_awaited()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"topic": "Customer Records"}, "topic must be one or two lowercase words"),
        ({"trigger": "sometimes"}, "Invalid integration action trigger or origin"),
        ({"entry_ids": ["a", "a"]}, "Select one to three unique integration directory ids"),
        ({"entry_ids": []}, "Select one to three unique integration directory ids"),
    ],
)
async def test_malformed_request_is_refused_before_any_read(
    harness: SimpleNamespace, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await _offer(**overrides)

    harness.locks.assert_not_awaited()


async def test_provider_name_topic_is_refused_after_resolving_states(harness: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="topic must be a generic noun"):
        await _offer(topic="acme crm")

    assert harness.session.executions == []


async def test_offer_without_a_user_message_is_refused_before_persisting(harness: SimpleNamespace) -> None:
    harness.session = _Session({"same_turn": False, "proactive": False, "last_states": {}}, None)

    with pytest.raises(ValueError, match="require a user message"):
        await _offer()

    assert harness.session.added == []
    assert harness.session.commits == 0
