from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
import pytest

from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError, ToolValidationError
from framework.models.agent_models import PlanOperation, StepStatus
from framework.services.artifact_service import ArtifactService
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import plan_update as plan_update_module
from tools.internal.plan_contract import is_plan_steps_payload
from tools.internal.plan_update import PlanStepNotFoundError, StepUpdate, UserStepUpdate

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_test"
_MSG_ID = "msg_test"
_ART_ID = "art_test123"
_KWARGS = {
    "runtime": build_tool_runtime_context(
        call_id="call_plan_update",
        conversation_id=_CONV_ID,
        message_id=_MSG_ID,
    )
}

_patch_get = lambda rv: patch.object(  # noqa: E731
    ArtifactService, "get_artifact", new_callable=AsyncMock, return_value=rv
)
_patch_get_seq = lambda *rv: patch.object(  # noqa: E731
    ArtifactService, "get_artifact", new_callable=AsyncMock, side_effect=list(rv)
)
_patch_update = lambda **kw: patch.object(  # noqa: E731
    ArtifactService, "update_artifact_content", new_callable=AsyncMock, **kw
)


def _make_plan(version: object, steps: list[dict] | None = None) -> ArtifactData:
    if steps is None:
        steps = [
            {"id": "step_1", "content": "First", "status": "pending", "order": 0},
            {"id": "step_2", "content": "Second", "status": "pending", "order": 1},
            {"id": "step_3", "content": "Third", "status": "pending", "order": 2},
        ]
    return ArtifactData(
        id=_ART_ID,
        conversation_id=_CONV_ID,
        artifact_type="draft_plan",
        content={"version": version, "title": "Test plan", "steps": steps},
    )


async def _run_update(**call_kwargs) -> list[dict]:
    return [item for item in await _collect_update(**call_kwargs) if item.get("type") != "artifact_result_delta"]


async def _collect_update(**call_kwargs) -> list[dict]:
    from tools.internal.plan_update import update_plan

    call_kwargs["updates"] = [StepUpdate.model_validate(update) for update in call_kwargs["updates"]]
    results = []
    async for item in update_plan(**call_kwargs):
        results.append(item)
    return results


async def test_complete_step():
    plan = _make_plan(version=3)
    updated = _make_plan(version=4)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        results = await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_2"}],
            **_KWARGS,
        )

    assert len(results) == 1
    assert results[0]["artifact_ids"] == [_ART_ID]
    assert results[0]["version"] == 4
    step_2 = next(s for s in results[0]["steps"] if s["id"] == "step_2")
    assert step_2["status"] == "completed"

    written_content = mock_update.call_args.kwargs["content"]
    assert written_content["version"] == 4
    assert mock_update.call_args.kwargs["expected_version"] == 3


async def test_update_plan_emits_live_artifact_delta_before_terminal_result():
    plan = _make_plan(version=1)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated),
    ):
        results = await _collect_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )

    assert len(results) == 2
    live_delta, terminal_result = results
    assert live_delta["type"] == "artifact_result_delta"
    assert live_delta["artifact_id"] == _ART_ID
    assert live_delta["artifact_type"] == "draft_plan"
    assert live_delta["conversation_id"] == _CONV_ID
    assert live_delta["content"]["version"] == 2
    assert live_delta["content"]["steps"][0]["status"] == "completed"
    assert terminal_result["artifact_ids"] == [_ART_ID]
    assert "artifact_id" not in terminal_result
    assert "artifact_type" not in terminal_result
    assert terminal_result["version"] == 2
    assert terminal_result["steps"][0]["status"] == "completed"


async def test_add_step_computes_next_id():
    plan = _make_plan(version=1)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        results = await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "add_step", "step_content": "New step"}],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    new_step = written_steps[-1]
    assert new_step["id"] == "step_4"
    assert new_step["content"] == "New step"
    assert new_step["status"] == "pending"
    assert len(results) == 1


async def test_remove_step_reindexes_order():
    plan = _make_plan(version=2)
    updated = _make_plan(version=3)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        results = await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "remove_step", "step_id": "step_2"}],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    assert len(written_steps) == 2
    assert [s["id"] for s in written_steps] == ["step_1", "step_3"]
    assert [s["order"] for s in written_steps] == [0, 1]
    assert len(results) == 1


async def test_batch_complete_and_start():
    """Complete step_1 and start step_2 in one call."""
    plan = _make_plan(version=1)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        results = await _run_update(
            artifact_id=_ART_ID,
            updates=[
                {"operation": "complete_step", "step_id": "step_1"},
                {"operation": "start_step", "step_id": "step_2"},
            ],
            **_KWARGS,
        )

    assert len(results) == 1
    assert results[0]["version"] == 2
    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    step_1 = next(s for s in written_steps if s["id"] == "step_1")
    step_2 = next(s for s in written_steps if s["id"] == "step_2")
    assert step_1["status"] == "completed"
    assert step_2["status"] == "in_progress"
    assert mock_update.call_count == 1


async def test_version_conflict_retries_and_succeeds():
    """First write hits optimistic lock; retry with fresh read succeeds."""
    plan_v4 = _make_plan(version=4)
    plan_v5 = _make_plan(version=5)
    updated = _make_plan(version=6)

    mock_update = AsyncMock(side_effect=[OptimisticLockError("version is 5, expected 4"), updated])

    # Initial keyed lookup reads v4; the retry after the conflict re-reads v5.
    with (
        _patch_get_seq(plan_v4, plan_v5),
        patch.object(ArtifactService, "update_artifact_content", mock_update),
    ):
        results = await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )

    assert len(results) == 1
    assert results[0]["version"] == 6
    assert mock_update.call_count == 2

    assert mock_update.call_args_list[0].kwargs["expected_version"] == 4
    assert mock_update.call_args_list[1].kwargs["expected_version"] == 5


async def test_version_conflict_exhausted_raises_tool_error():
    """All retry attempts fail — surfaces ToolError."""
    plan = _make_plan(version=1)
    conflict = OptimisticLockError("version is 2, expected 1")

    with (
        _patch_get(plan),
        _patch_update(side_effect=conflict),
        pytest.raises(ToolError, match="version is 2"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


async def test_plan_not_found_raises_tool_error():
    with (
        _patch_get(None),
        pytest.raises(ToolError, match="not found"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


async def test_step_not_found_raises_tool_error():
    plan = _make_plan(version=1)

    with (
        _patch_get(plan),
        pytest.raises(ToolError, match="step_99 not found"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_99"}],
            **_KWARGS,
        )


async def test_update_plan_rejects_too_many_updates_at_the_schema_boundary():
    from tools.internal.plan_update import update_plan

    with pytest.raises(ToolValidationError, match="at most 20 items"):
        update_plan.get().validate_parameters(
            {
                "artifact_id": _ART_ID,
                "updates": [{"operation": "complete_step", "step_id": "step_1"}]
                * (plan_update_module.MAX_PLAN_UPDATES + 1),
            }
        )


@pytest.mark.parametrize(
    "steps",
    [
        [{"id": "step_1", "content": "First", "status": "blocked", "order": 0}],
        [{"id": "step_1", "content": "First", "status": "pending"}],
        [{"id": "step_1", "content": "First", "status": "pending", "order": True}],
        [{"id": "step_1", "content": "First", "status": "pending", "order": -1}],
        [{"id": "step-1", "content": "First", "status": "pending", "order": 0}],
        [{"id": "step_1", "content": "   ", "status": "pending", "order": 0}],
        [{"id": "step_1", "content": "First", "status": "pending", "order": 0, "extra": "field"}],
        [
            {"id": "step_1", "content": "First", "status": "pending", "order": 0},
            {"id": "step_1", "content": "Second", "status": "pending", "order": 1},
        ],
        [{"id": "step_1", "content": "First", "status": "pending", "order": 1}],
    ],
)
async def test_update_plan_rejects_invalid_plan_artifact_payload(steps):
    plan = _make_plan(version=1, steps=steps)

    with (
        _patch_get(plan),
        pytest.raises(ToolError, match="invalid steps payload"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


@pytest.mark.parametrize("version", [0, -1, True, "1"])
async def test_update_plan_rejects_invalid_plan_version_payload(version):
    plan = _make_plan(version=version)

    with (
        _patch_get(plan),
        pytest.raises(ToolError, match="invalid version payload"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


async def test_update_plan_schema_states_which_operations_each_step_field_applies_to() -> None:
    """Fails when the provider-facing update_plan item schema stops stating per-operation field rules."""
    items = plan_update_module.update_plan.get().get_tool_definition()["function"]["parameters"]["properties"][
        "updates"
    ]["items"]

    assert items == {
        "additionalProperties": False,
        "description": "An agent-facing plan update operation.",
        "properties": {
            "operation": {
                "enum": ["add_step", "update_step", "remove_step", "move_step", "start_step", "complete_step"],
                "type": "string",
            },
            "step_id": {
                "maxLength": 64,
                "pattern": "^step_\\d+$",
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Required when operation is one of 'update_step', 'remove_step', 'move_step', 'start_step', "
                    "'complete_step'; otherwise omit it or pass null."
                ),
            },
            "step_content": {
                "maxLength": 1000,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Required when operation is one of 'add_step', 'update_step'; otherwise omit it or pass null."
                ),
            },
            "new_index": {
                "type": ["integer", "null"],
                "default": None,
                "description": (
                    "Only valid when operation is one of 'add_step', 'move_step'; otherwise omit it or pass null."
                ),
            },
        },
        "required": ["operation"],
        "type": "object",
    }


@pytest.mark.parametrize(
    "update",
    [
        {"operation": "complete_step"},
        {"operation": "move_step", "new_index": 0},
        {"operation": "add_step"},
        {"operation": "update_step", "step_id": "step_1"},
        {"operation": "complete_step", "step_id": "step_1", "new_index": 0},
        {"operation": "remove_step", "step_id": "step_1", "step_content": "Unused"},
    ],
)
async def test_update_plan_rejects_inapplicable_step_fields_at_the_tool_boundary(update: dict[str, object]) -> None:
    """Fails when a step update missing its operation's field, or carrying another operation's, passes validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        plan_update_module.update_plan.get().validate_parameters({"artifact_id": _ART_ID, "updates": [update]})

    assert [(error["field"], error["error_type"]) for error in exc_info.value.details["validation_errors"]] == [
        ("updates.0", "value_error")
    ]


@pytest.mark.parametrize(
    "update",
    [
        {"operation": "set_status", "step_id": "step_1"},
        {"operation": "update_step", "step_id": "step_1", "step_content": "Edited", "status": "completed"},
    ],
)
async def test_user_step_update_rejects_inapplicable_status(update: dict[str, object]) -> None:
    """Fails when a user plan op without its set_status status, or with a stray status, validates."""
    with pytest.raises(ValidationError) as exc_info:
        UserStepUpdate.model_validate(update)

    assert [(error["loc"], error["type"]) for error in exc_info.value.errors()] == [((), "value_error")]


async def test_update_plan_rejects_blank_step_content():
    plan = _make_plan(version=1)

    with (
        _patch_get(plan),
        pytest.raises(ToolError, match="step_content is required"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "add_step", "step_content": "   "}],
            **_KWARGS,
        )


async def test_set_status_completes_without_demoting_others():
    steps = [
        {"id": "step_1", "content": "First", "status": "in_progress", "order": 0},
        {"id": "step_2", "content": "Second", "status": "pending", "order": 1},
    ]
    result = plan_update_module._apply_update(
        steps, UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_2", status=StepStatus.COMPLETED)
    )
    assert {s["id"]: s["status"] for s in result} == {"step_1": "in_progress", "step_2": "completed"}


async def test_set_status_in_progress_leaves_other_in_progress_steps_untouched():
    steps = [
        {"id": "step_1", "content": "First", "status": "in_progress", "order": 0},
        {"id": "step_2", "content": "Second", "status": "pending", "order": 1},
    ]
    result = plan_update_module._apply_update(
        steps, UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_2", status=StepStatus.IN_PROGRESS)
    )
    assert {s["id"]: s["status"] for s in result} == {"step_1": "in_progress", "step_2": "in_progress"}


async def test_apply_update_missing_target_raises_step_not_found():
    steps = [{"id": "step_1", "content": "First", "status": "pending", "order": 0}]
    with pytest.raises(PlanStepNotFoundError, match="step_9 not found"):
        plan_update_module._apply_update(steps, StepUpdate(operation=PlanOperation.COMPLETE_STEP, step_id="step_9"))


async def test_update_plan_rejects_set_status_operation():
    """set_status is the user-facing verb; the agent keeps start_step/complete_step."""
    from tools.internal.plan_update import update_plan

    with pytest.raises(ToolValidationError, match="updates.0.operation"):
        update_plan.get().validate_parameters(
            {
                "artifact_id": _ART_ID,
                "updates": [{"operation": "set_status", "step_id": "step_1", "status": "completed"}],
            }
        )


async def test_agent_step_update_schema_excludes_user_only_status_operation() -> None:
    properties = StepUpdate.model_json_schema()["properties"]

    assert "status" not in properties
    assert "set_status" not in properties["operation"]["enum"]


async def test_update_plan_accepts_step_update_models_and_trims_content():
    plan = _make_plan(version=1)
    updated = _make_plan(version=2)
    update = plan_update_module.StepUpdate(
        operation=PlanOperation.UPDATE_STEP,
        step_id="step_1",
        step_content="  Revised step  ",
    )

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(artifact_id=_ART_ID, updates=[update], **_KWARGS)

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    assert written_steps[0]["content"] == "Revised step"


async def test_update_plan_keys_on_artifact_id():
    """The artifact id is the plan's only handle: the write targets exactly it."""
    plan = _make_plan(version=7)
    updated = _make_plan(version=8)

    with (
        _patch_get(plan) as mock_get,
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )

    assert mock_get.await_args.args == (_ART_ID,)
    assert mock_update.call_args.kwargs["artifact_id"] == _ART_ID
    assert mock_update.call_args.kwargs["expected_version"] == 7


async def test_update_plan_rejects_wrong_conversation():
    """A plan from another conversation is not addressable through this call."""
    plan = ArtifactData(
        id=_ART_ID,
        conversation_id="conv_other",
        artifact_type="draft_plan",
        content=_make_plan(1).content,
    )
    with (
        _patch_get(plan),
        pytest.raises(ToolError, match="not found"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


async def test_update_plan_rejects_non_plan_artifact():
    """A non-plan artifact id is rejected rather than mutated as a plan."""
    other = ArtifactData(
        id=_ART_ID,
        conversation_id=_CONV_ID,
        artifact_type="draft_email",
        content={"subject": "hi"},
    )
    with (
        _patch_get(other),
        pytest.raises(ToolError, match="not found"),
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            **_KWARGS,
        )


def _mixed_status_steps() -> list[dict]:
    return [
        {"id": "step_1", "content": "First", "status": "completed", "order": 0},
        {"id": "step_2", "content": "Second", "status": "in_progress", "order": 1},
        {"id": "step_3", "content": "Third", "status": "pending", "order": 2},
    ]


@pytest.mark.parametrize(
    "new_index,expected_ids",
    [
        (0, ["step_3", "step_1", "step_2"]),
        (1, ["step_1", "step_3", "step_2"]),
        (2, ["step_1", "step_2", "step_3"]),
    ],
)
async def test_move_step_reindexes_and_preserves_ids_and_statuses(new_index, expected_ids):
    plan = _make_plan(version=1, steps=_mixed_status_steps())
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "move_step", "step_id": "step_3", "new_index": new_index}],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    assert [s["id"] for s in written_steps] == expected_ids
    assert [s["order"] for s in written_steps] == [0, 1, 2]
    status_by_id = {s["id"]: s["status"] for s in written_steps}
    assert status_by_id == {"step_1": "completed", "step_2": "in_progress", "step_3": "pending"}
    assert is_plan_steps_payload(written_steps)


@pytest.mark.parametrize(
    "update,message",
    [
        ({"operation": "move_step", "step_id": "step_2"}, "new_index is required for move_step"),
        (
            {"operation": "move_step", "step_id": "step_2", "new_index": 3},
            "new_index 3 is out of range for move_step: use a position from 0 to 2",
        ),
        (
            {"operation": "add_step", "step_content": "Late", "new_index": 4},
            "new_index 4 is out of range for add_step: use a position from 0 to 3",
        ),
        (
            {"operation": "add_step", "step_content": "Early", "new_index": -1},
            "new_index -1 is out of range for add_step: use a position from 0 to 3",
        ),
    ],
)
async def test_move_or_add_step_rejects_missing_or_out_of_range_new_index(update, message):
    plan = _make_plan(version=1)

    with (
        _patch_get(plan),
        _patch_update(return_value=_make_plan(version=2)) as mock_update,
        pytest.raises(ToolError, match=message),
    ):
        await _run_update(artifact_id=_ART_ID, updates=[update], **_KWARGS)
    mock_update.assert_not_called()


async def test_add_step_with_new_index_inserts_mid_plan():
    plan = _make_plan(version=1)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "add_step", "step_content": "Inserted", "new_index": 1}],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    assert [s["id"] for s in written_steps] == ["step_1", "step_4", "step_2", "step_3"]
    assert [s["order"] for s in written_steps] == [0, 1, 2, 3]
    inserted = written_steps[1]
    assert inserted["content"] == "Inserted"
    assert inserted["status"] == "pending"
    assert is_plan_steps_payload(written_steps)


async def test_start_step_leaves_other_in_progress_steps_untouched():
    steps = [
        {"id": "step_1", "content": "First", "status": "in_progress", "order": 0},
        {"id": "step_2", "content": "Second", "status": "pending", "order": 1},
    ]
    plan = _make_plan(version=1, steps=steps)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[{"operation": "start_step", "step_id": "step_2"}],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    status_by_id = {s["id"]: s["status"] for s in written_steps}
    assert status_by_id == {"step_1": "in_progress", "step_2": "in_progress"}
    assert sum(1 for s in written_steps if s["status"] == "in_progress") == 2
    assert is_plan_steps_payload(written_steps)


async def test_batch_two_start_steps_yields_multiple_in_progress():
    steps = [
        {"id": "step_1", "content": "First", "status": "pending", "order": 0},
        {"id": "step_2", "content": "Second", "status": "pending", "order": 1},
    ]
    plan = _make_plan(version=1, steps=steps)
    updated = _make_plan(version=2)

    with (
        _patch_get(plan),
        _patch_update(return_value=updated) as mock_update,
    ):
        await _run_update(
            artifact_id=_ART_ID,
            updates=[
                {"operation": "start_step", "step_id": "step_1"},
                {"operation": "start_step", "step_id": "step_2"},
            ],
            **_KWARGS,
        )

    written_steps = mock_update.call_args.kwargs["content"]["steps"]
    status_by_id = {s["id"]: s["status"] for s in written_steps}
    assert status_by_id == {"step_1": "in_progress", "step_2": "in_progress"}
    assert sum(1 for s in written_steps if s["status"] == "in_progress") == 2
    assert is_plan_steps_payload(written_steps)


async def test_update_plan_rejects_extra_step_update_fields_at_the_schema_boundary():
    from tools.internal.plan_update import update_plan

    with pytest.raises(ToolValidationError, match="Unknown parameter 'updates.0.unknown'"):
        update_plan.get().validate_parameters(
            {
                "artifact_id": _ART_ID,
                "updates": [{"operation": "complete_step", "step_id": "step_1", "unknown": True}],
            }
        )
