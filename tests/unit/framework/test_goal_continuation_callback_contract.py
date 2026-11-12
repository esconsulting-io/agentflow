from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from typing import Any

import pytest

from app.schemas.goals import GoalContinuationCallbackRequest
from framework.goals.models import GoalContinuationData, GoalContinuationRequest, GoalRunData
from framework.services.goal_continuation_runner import _winning_wait_config
from framework.services.goal_wake import WakeReason, continuation_wake_event_type

_ENVIRONMENT_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "goal_continuation_callback.golden.json"
pytestmark = [pytest.mark.unit, pytest.mark.fast]

# This fixture is duplicated in ContosoUS/api at
# src/services/agentflow/__fixtures__/goalContinuationCallback.golden.json. Any change here MUST land in both
# repos in the same deploy window; the producing side (api) changes first only with a consumer-compatible
# additive change.
_GOLDEN_CALLBACK_BODY: dict[str, Any] = json.loads(_ENVIRONMENT_PATH.read_text())


def _goal() -> GoalRunData:
    now = datetime(2026, 8, 1, 12, 0, 0)
    return GoalRunData(
        id="33333333-3333-4333-8333-333333333333",
        conversation_id="44444444-4444-4444-8444-444444444444",
        objective="Follow up after the customer reply",
        status="waiting",
        version=7,
        created_at=now,
        updated_at=now,
    )


def _continuation() -> GoalContinuationData:
    now = datetime(2026, 8, 1, 12, 0, 0)
    return GoalContinuationData(
        id="gcont_callback_contract",
        goal_id="33333333-3333-4333-8333-333333333333",
        conversation_id="44444444-4444-4444-8444-444444444444",
        goal_version=7,
        status="active",
        summary="Wait for a customer reply or check in later",
        workflow_id="22222222-2222-4222-8222-222222222222",
        workflow_run_id="11111111-1111-4111-8111-111111111111",
        created_at=now,
        updated_at=now,
    )


def _event_type(callback: GoalContinuationCallbackRequest) -> tuple[str, str | None]:
    return continuation_wake_event_type(
        goal=_goal(),
        continuation=_continuation(),
        payload=GoalContinuationRequest(
            actor_type="workflow",
            actor_id=callback.actor_id,
            summary=callback.summary,
            source_event_id=callback.source_event_id,
            idempotency_key=callback.idempotency_key,
            metadata=callback.metadata,
        ),
        reason=WakeReason.EVENT_FIRED,
        feature_enabled=True,
    )


def test_continuation_callback_golden_fixture_matches_and_resolves_winning_branch() -> None:
    body = _GOLDEN_CALLBACK_BODY
    callback = GoalContinuationCallbackRequest.model_validate(body)

    assert _event_type(callback) == ("continuation_requested", None)
    assert _winning_wait_config(callback.metadata) == callback.metadata["waitSignature"]["config"]["branches"][1]


def test_continuation_callback_rejects_a_different_journey() -> None:
    body = deepcopy(_GOLDEN_CALLBACK_BODY)
    body["metadata"]["workflow"]["journeyUuid"] = "55555555-5555-4555-8555-555555555555"

    assert _event_type(GoalContinuationCallbackRequest.model_validate(body)) == (
        "continuation_ignored",
        "workflow_mismatch",
    )


def test_continuation_callback_without_workflow_uses_actor_id() -> None:
    body = deepcopy(_GOLDEN_CALLBACK_BODY)
    body["metadata"].pop("workflow")

    assert _event_type(GoalContinuationCallbackRequest.model_validate(body)) == ("continuation_requested", None)


def test_continuation_callback_without_actor_uses_workflow_instance() -> None:
    body = deepcopy(_GOLDEN_CALLBACK_BODY)
    body.pop("actor_id")

    assert _event_type(GoalContinuationCallbackRequest.model_validate(body)) == ("continuation_requested", None)

    body["metadata"]["workflow"]["instanceUuid"] = "55555555-5555-4555-8555-555555555555"

    assert _event_type(GoalContinuationCallbackRequest.model_validate(body)) == (
        "continuation_ignored",
        "workflow_run_mismatch",
    )


def test_continuation_callback_without_wake_result_falls_back_to_wait_config() -> None:
    body = deepcopy(_GOLDEN_CALLBACK_BODY)
    metadata = body["metadata"]
    metadata["wake_result"] = metadata.pop("wakeResult")
    callback = GoalContinuationCallbackRequest.model_validate(body)

    assert _event_type(callback) == ("continuation_requested", None)
    assert _winning_wait_config(callback.metadata) == callback.metadata["waitSignature"]["config"]
