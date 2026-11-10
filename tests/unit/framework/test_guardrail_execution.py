from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import set_auth_principal
from framework.guardrails import execution
from framework.guardrails.constants import GUARDRAIL_BLOCK_STATE
from framework.guardrails.definitions import load_guardrail_definitions
from framework.guardrails.prompt_guardrails import GuardrailVerdict

pytestmark = pytest.mark.unit


class _GuardrailDB:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    async def list_active_agent_guardrails(self, agent_id: str) -> list[dict[str, object]]:
        assert agent_id == "agent-1"
        return self.rows


def _row(
    slug: str,
    *,
    stage: str,
    execution_mode: str,
    evaluator_type: str,
    cadence: str = "every_turn",
    config: dict[str, object] | None = None,
) -> dict[str, object]:
    is_llm = evaluator_type == "llm"
    return {
        "slug": slug,
        "stage": stage,
        "execution_mode": execution_mode,
        "evaluator_type": evaluator_type,
        "cadence": cadence,
        "policy": "Evaluate this content." if is_llm else None,
        "model": "openai/gpt-5.4-mini" if is_llm else None,
        "config": config or {},
        "replacement_message": f"Blocked by {slug}.",
        "available": True,
    }


def _scoped_guardrail_principal(*, slug: str, enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": "guardrail",
                        "resource_id": slug,
                        "strategy": "enablement",
                        "binding_action": "add" if enabled else "remove",
                        "enabled": enabled,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )


@pytest.mark.asyncio
async def test_resolve_execution_plan_partitions_stage_and_mode(monkeypatch) -> None:
    rows = []
    for definition in load_guardrail_definitions():
        rows.append(
            {
                "slug": definition.slug,
                "stage": definition.stage,
                "execution_mode": definition.execution_mode,
                "evaluator_type": definition.evaluator_type,
                "cadence": definition.cadence,
                "policy": definition.default_policy,
                # Catalog convergence stores a tenant-resolved model for LLM guardrails.
                "model": definition.default_model
                or ("openai/gpt-5.4-mini" if definition.evaluator_type == "llm" else None),
                "config": dict(definition.default_config),
                "replacement_message": definition.default_replacement_message,
                "available": True,
            }
        )
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB(rows)))

    plan = (await execution.resolve_guardrail_execution_plan("agent-1")).for_turn(is_first_message=False)

    assert [item.slug for item in plan.prompt_blocking] == ["prompt_injection_detection"]
    assert [item.slug for item in plan.prompt_background] == ["pii_detection"]
    assert [item.slug for item in plan.response_blocking] == [
        "maximum_response_length",
        "citation_markup",
        "email_html_compatibility",
    ]
    assert plan.response_background == ()


@pytest.mark.asyncio
async def test_resolve_execution_plan_uses_assigned_instance_cadence(monkeypatch) -> None:
    rows = [
        _row(
            "pii_detection",
            stage="prompt",
            execution_mode="background",
            evaluator_type="llm",
            cadence="first_message",
        ),
        _row(
            "adherence_detection",
            stage="prompt",
            execution_mode="background",
            evaluator_type="llm",
            cadence="every_turn",
        ),
        _row(
            "maximum_response_length",
            stage="response",
            execution_mode="blocking",
            evaluator_type="deterministic",
            cadence="first_message",
            config={"max_characters": 100},
        ),
    ]
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB(rows)))

    first_message_plan = await execution.resolve_guardrail_execution_plan("agent-1")
    later_message_plan = (await execution.resolve_guardrail_execution_plan("agent-1")).for_turn(is_first_message=False)

    assert [item.slug for item in first_message_plan.prompt_background] == [
        "pii_detection",
        "adherence_detection",
    ]
    assert [item.slug for item in first_message_plan.response_blocking] == ["maximum_response_length"]
    assert [item.slug for item in later_message_plan.prompt_background] == ["adherence_detection"]
    assert later_message_plan.response_blocking == ()


@pytest.mark.asyncio
async def test_scoped_guardrail_remove_filters_execution_plan_and_direct_evaluation(monkeypatch) -> None:
    row = _row(
        "maximum_response_length",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        config={"max_characters": 1},
    )
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB([row])))
    set_auth_principal(_scoped_guardrail_principal(slug="maximum_response_length", enabled=False))
    try:
        plan = await execution.resolve_guardrail_execution_plan("agent-1")
        guardrail = execution._runtime_from_row(  # noqa: SLF001 - direct-boundary regression
            row,
            {item.slug: item for item in load_guardrail_definitions()},
        )
        result = await execution.evaluate_guardrails(
            "too long",
            (guardrail,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
    finally:
        set_auth_principal(None)

    assert plan.response_blocking == ()
    assert result.passed is True


@pytest.mark.asyncio
async def test_mandatory_guardrail_cannot_be_removed_by_descendant_policy() -> None:
    definition = next(item for item in load_guardrail_definitions() if item.slug == "maximum_response_length")
    guardrail = execution.GuardrailRuntime(
        slug="maximum_response_length",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        cadence="every_turn",
        policy=None,
        model=None,
        config={"max_characters": 1},
        replacement_message="Response too long.",
        deterministic_evaluator=definition.deterministic_evaluator,
        mandatory=True,
        available=False,
    )
    set_auth_principal(_scoped_guardrail_principal(slug=guardrail.slug, enabled=False))
    try:
        result = await execution.evaluate_guardrails(
            "too long",
            (guardrail,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
    finally:
        set_auth_principal(None)

    assert result.passed is False


@pytest.mark.asyncio
async def test_descendant_enablement_cannot_restore_an_unavailable_guardrail(monkeypatch) -> None:
    row = _row(
        "maximum_response_length",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        config={"max_characters": 1},
    )
    row["available"] = False
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB([row])))
    set_auth_principal(_scoped_guardrail_principal(slug="maximum_response_length", enabled=True))
    try:
        plan = await execution.resolve_guardrail_execution_plan("agent-1")
        runtime = execution._runtime_from_row(row, {item.slug: item for item in load_guardrail_definitions()})
        result = await execution.evaluate_guardrails(
            "too long",
            (runtime,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
    finally:
        set_auth_principal(None)
    assert plan.response_blocking == ()
    assert result.passed is True


@pytest.mark.asyncio
async def test_maximum_response_length_counts_unicode_code_points() -> None:
    definition = next(item for item in load_guardrail_definitions() if item.slug == "maximum_response_length")
    guardrail = execution.GuardrailRuntime(
        slug="maximum_response_length",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        cadence="every_turn",
        policy=None,
        model=None,
        config={"max_characters": 3},
        replacement_message="Response too long.",
        deterministic_evaluator=definition.deterministic_evaluator,
    )

    assert (
        await execution.evaluate_guardrails(
            "a😀b",
            (guardrail,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
    ).passed is True
    result = await execution.evaluate_guardrails(
        "a😀bc", (guardrail,), stage="response", tenant=None, conversation_id=None, root_call_id=None, model_policy=None
    )

    assert result.passed is False
    assert result.triggered_guardrail_ids == ("maximum_response_length",)
    assert result.feedback == ("The response is 4 characters; revise it to at most 3 characters.",)
    assert result.replacement_message == "Response too long."


@pytest.mark.asyncio
async def test_invalid_maximum_response_length_config_fails_at_plan_boundary(monkeypatch) -> None:
    rows = [
        _row(
            "maximum_response_length",
            stage="response",
            execution_mode="blocking",
            evaluator_type="deterministic",
            config={"max_characters": 0},
        )
    ]
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB(rows)))

    with pytest.raises(ValueError, match="config.max_characters"):
        await execution.resolve_guardrail_execution_plan("agent-1")


@pytest.mark.asyncio
async def test_non_matching_cadence_is_still_validated(monkeypatch) -> None:
    rows = [
        _row(
            "adherence_detection",
            stage="prompt",
            execution_mode="background",
            evaluator_type="llm",
            cadence="invalid",
        )
    ]
    monkeypatch.setattr(execution, "get_database", AsyncMock(return_value=_GuardrailDB(rows)))

    with pytest.raises(ValueError, match="invalid cadence"):
        (await execution.resolve_guardrail_execution_plan("agent-1")).for_turn(is_first_message=False)


@pytest.mark.asyncio
async def test_llm_response_guardrail_uses_response_stage_and_returns_feedback(monkeypatch) -> None:
    evaluate = AsyncMock(
        return_value=GuardrailVerdict(
            state=GUARDRAIL_BLOCK_STATE,
            label="Unsupported claim",
            evidence="The answer states a claim without support.",
            triggered_guardrail_ids=("response_policy",),
        )
    )
    monkeypatch.setattr(
        "framework.guardrails.prompt_guardrails.evaluate_guardrail_policies",
        evaluate,
    )
    guardrail = execution.GuardrailRuntime(
        slug="response_policy",
        stage="response",
        execution_mode="blocking",
        evaluator_type="llm",
        cadence="every_turn",
        policy="Every claim must be supported.",
        model="openai/gpt-5.4-mini",
        config={},
        replacement_message="The response did not pass review.",
    )

    result = await execution.evaluate_guardrails(
        "An unsupported answer.",
        (guardrail,),
        stage="response",
        tenant="tenant-1",
        conversation_id="conversation-1",
        root_call_id="call-1",
        model_policy=None,
    )

    assert result.passed is False
    assert result.feedback == ("The answer states a claim without support.",)
    assert result.replacement_message == "The response did not pass review."
    assert evaluate.await_args.kwargs["content_stage"] == "response"


@pytest.mark.asyncio
async def test_background_response_guardrail_records_flagged_audit_metadata(monkeypatch) -> None:
    record_evaluation = AsyncMock()
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.record_run_guardrail_evaluation",
        record_evaluation,
    )
    guardrail = execution.GuardrailRuntime(
        slug="response_policy",
        stage="response",
        execution_mode="background",
        evaluator_type="llm",
        cadence="every_turn",
        policy="Every claim must be supported.",
        model="openai/gpt-5.4-mini",
        config={},
        replacement_message="Unused for background evaluation.",
    )
    evaluation = execution.GuardrailEvaluation(
        passed=False,
        state=GUARDRAIL_BLOCK_STATE,
        label="Unsupported claim",
        triggered_guardrail_ids=(guardrail.slug,),
    )

    await execution.record_guardrail_run_evaluation(
        "run-1",
        (guardrail,),
        stage="response",
        execution_mode="background",
        started_at=0.0,
        evaluation=evaluation,
    )

    recorded = record_evaluation.await_args.args[2]
    assert record_evaluation.await_args.args[:2] == ("run-1", "response:background")
    assert recorded["status"] == "flagged"
    assert recorded["stage"] == "response"
    assert recorded["execution_mode"] == "background"
