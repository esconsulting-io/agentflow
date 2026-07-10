from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints import artifacts as artifacts_module
from app.endpoints.artifacts import ArtifactContentUpdate, PlanStepOp, _apply_plan_ops
from framework.exceptions import OptimisticLockError
from framework.models.agent_models import PlanOperation
from framework.services.artifact_service import ArtifactService
from tools.internal.plan_update import PlanStepNotFoundError, UserPlanOpError

pytestmark = [pytest.mark.unit]

_USER = SimpleNamespace(auth0_user_id="user_1")


def test_content_update_parses_camelcase_ops() -> None:
    body = ArtifactContentUpdate.model_validate(
        {"ops": [{"operation": "set_status", "stepId": "step_2", "status": "completed"}]}
    )

    assert body.content is None
    assert body.expected_version is None
    assert len(body.ops) == 1
    op = body.ops[0]
    assert isinstance(op, PlanStepOp)
    assert op.operation == PlanOperation.SET_STATUS
    assert op.step_id == "step_2"


def test_content_update_rejects_both_content_and_ops() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        ArtifactContentUpdate.model_validate(
            {"content": {"a": 1}, "ops": [{"operation": "add_step", "stepContent": "x"}]}
        )


def test_content_update_rejects_neither_content_nor_ops() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        ArtifactContentUpdate.model_validate({"expectedVersion": 1})


def test_content_update_accepts_content_only() -> None:
    body = ArtifactContentUpdate.model_validate({"content": {"a": 1}, "expectedVersion": 2})

    assert body.ops is None
    assert body.content == {"a": 1}
    assert body.expected_version == 2


def test_content_update_rejects_expected_version_with_ops() -> None:
    with pytest.raises(ValidationError, match="only valid with 'content'"):
        ArtifactContentUpdate.model_validate(
            {
                "ops": [{"operation": "set_status", "stepId": "step_2", "status": "completed"}],
                "expectedVersion": 7,
            }
        )


def test_plan_step_op_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        PlanStepOp.model_validate({"operation": "add_step", "stepContent": "x", "bogus": 1})


def test_plan_step_op_rejects_agent_only_operation() -> None:
    with pytest.raises(ValidationError, match="Input should be"):
        PlanStepOp.model_validate({"operation": "start_step", "stepId": "step_1"})


def _ops() -> list[PlanStepOp]:
    return [PlanStepOp(operation=PlanOperation.SET_STATUS, step_id="step_1", status="completed")]


async def test_apply_plan_ops_maps_user_error_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(**_kwargs):
        raise UserPlanOpError("Step ops are only supported for draft_plan artifacts")

    monkeypatch.setattr(ArtifactService, "apply_plan_ops_for_user", staticmethod(_raise))

    with pytest.raises(HTTPException) as exc_info:
        await _apply_plan_ops("art_1", _ops(), _USER)
    assert exc_info.value.status_code == 400


async def test_apply_plan_ops_maps_step_not_found_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(**_kwargs):
        raise PlanStepNotFoundError("step_9")

    monkeypatch.setattr(ArtifactService, "apply_plan_ops_for_user", staticmethod(_raise))

    with pytest.raises(HTTPException) as exc_info:
        await _apply_plan_ops("art_1", _ops(), _USER)
    assert exc_info.value.status_code == 409


async def test_apply_plan_ops_maps_optimistic_lock_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(**_kwargs):
        raise OptimisticLockError("Optimistic lock failed: expected 5, found 6")

    monkeypatch.setattr(ArtifactService, "apply_plan_ops_for_user", staticmethod(_raise))

    with pytest.raises(HTTPException) as exc_info:
        await _apply_plan_ops("art_1", _ops(), _USER)
    assert exc_info.value.status_code == 409


async def test_apply_plan_ops_missing_artifact_maps_to_404(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(**_kwargs):
        return None

    monkeypatch.setattr(ArtifactService, "apply_plan_ops_for_user", staticmethod(_none))

    with pytest.raises(HTTPException) as exc_info:
        await _apply_plan_ops("art_1", _ops(), _USER)
    assert exc_info.value.status_code == 404


async def test_apply_plan_ops_returns_response_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()

    async def _ok(**_kwargs):
        return sentinel

    monkeypatch.setattr(ArtifactService, "apply_plan_ops_for_user", staticmethod(_ok))
    monkeypatch.setattr(artifacts_module, "_artifact_to_response", lambda artifact: artifact)

    result = await _apply_plan_ops("art_1", _ops(), _USER)
    assert result is sentinel
