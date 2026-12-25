"""Characterization of the retained-scope and response-Stop checks that need no database."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.batch import subtree_cancellation
from agentflow_core.batch.subtree_cancellation import (
    AdmissionCancellationSource,
    RootCancellationScope,
    _require_admitted_response_stop_intent,
    _retained_run_writer_revocation,
    _stop_retained_producers,
)
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.utils.principal_ref import canonical_principal_id

PRINCIPAL = canonical_principal_id(provider="auth0", issuer="https://issuer.test", subject="user-1", kind="human")
SCOPE = RootCancellationScope(root_call_id="root-1", agent_id="agent-1", scope_partition_key=None)
ADMISSION = AdmissionCancellationSource(
    kind="client_request_admission", admission_id="00000000-0000-4000-8000-000000000001"
)


class _RunsSession:
    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self.runs = runs
        self.params: list[dict[str, Any]] = []

    async def execute(self, _statement: Any, params: dict[str, Any]) -> Any:
        self.params.append(params)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.runs))


def _intent(**overrides: Any) -> dict[str, Any]:
    return {
        "job_id": "stop-1",
        "requested_by": PRINCIPAL,
        "authority": "conversation_editor",
        "tenant_id": "t1",
        "scope_partition_key": None,
        **overrides,
    }


@pytest.mark.parametrize("intent", [_intent(), _intent(started_at="2026-01-01T00:00:00+00:00")])
def test_admitted_response_stop_intent_accepts_both_exact_shapes(intent: dict[str, Any]) -> None:
    _require_admitted_response_stop_intent(intent)


@pytest.mark.parametrize(
    "intent",
    [None, "stop-1", _intent(authority="owner"), _intent(extra=True), {"job_id": "stop-1"}],
)
def test_admitted_response_stop_intent_rejects_any_other_shape(intent: Any) -> None:
    with pytest.raises(PermissionError, match="invalid admitted intent"):
        _require_admitted_response_stop_intent(intent)


async def test_run_without_writer_fence_has_no_revocation_to_drain() -> None:
    session = _RunsSession([{"extra_metadata": {}}])
    result = await _retained_run_writer_revocation(
        session,
        ADMISSION,
        conversation_id="conv-1",
        parent_call_id="root-1",
        root_scope=SCOPE,
        tenant_id="t1",
        user_id=PRINCIPAL,
    )
    assert result == ((), None)
    assert session.params[0]["run_id"] is None
    assert session.params[0]["agent_id"] == "agent-1"


async def test_ambiguous_actual_run_is_rejected() -> None:
    with pytest.raises(PermissionError, match="one actual run"):
        await _retained_run_writer_revocation(
            _RunsSession([{"extra_metadata": {}}, {"extra_metadata": {}}]),
            ADMISSION,
            conversation_id="conv-1",
            parent_call_id="root-1",
            root_scope=SCOPE,
            tenant_id="t1",
            user_id=PRINCIPAL,
        )


async def test_producers_are_signalled_then_required_inactive_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, str]] = []

    async def deliver(handle: str, *, tenant: str, user_id: str) -> bool:
        events.append(("deliver", handle))
        return True

    async def inactive(handle: str, *, timeout: float, require_visibility: bool) -> bool:
        events.append(("inactive", handle))
        return True

    monkeypatch.setattr(subtree_cancellation.config_settings, "REDIS_URL", "redis://test")
    monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", deliver)
    monkeypatch.setattr(subtree_cancellation, "wait_for_call_inactive", inactive)

    await _stop_retained_producers(["a", "b"], tenant_id="t1", user_id=PRINCIPAL)

    assert events == [("deliver", "a"), ("inactive", "a"), ("deliver", "b"), ("inactive", "b")]


async def test_undelivered_stop_leaves_the_producer_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subtree_cancellation.config_settings, "REDIS_URL", "redis://test")
    monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", AsyncMock(return_value=False))
    wait = AsyncMock(return_value=True)
    monkeypatch.setattr(subtree_cancellation, "wait_for_call_inactive", wait)

    with pytest.raises(OperationCancelled):
        await _stop_retained_producers(["a"], tenant_id="t1", user_id=PRINCIPAL)
    wait.assert_not_awaited()
