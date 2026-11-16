from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock, Mock, call

import pytest

from config.settings import DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.execution.scoped_runtime import RuntimeModelPolicyOverlay
from framework.guardrails import execution as guardrail_execution, prompt_guardrails
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GPT_OSS_SAFEGUARD_MODEL,
    GUARDRAIL_BLOCK_STATE,
    GUARDRAIL_CAUTION_STATE,
    GUARDRAIL_CLEAR_STATE,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
    GuardrailEvaluationStatus,
)
from framework.guardrails.execution import GuardrailExecutionPlan, GuardrailRuntime
from framework.guardrails.types import GuardrailRuntimeSettings
from framework.services.execution_contract import TERMINAL_OUTCOME_BLOCKED
from framework.services.tenant_llm_service import TenantModelPolicy, TenantModelPolicyError

pytestmark = pytest.mark.unit

REPLACEMENT_MESSAGE = "Custom blocked message."


@pytest.fixture(autouse=True)
def _reset_failed_open_counts():
    prompt_guardrails._failed_open_counts_by_tenant.clear()
    yield
    prompt_guardrails._failed_open_counts_by_tenant.clear()


def _user_part(part_id: str, seq: int, *, hidden: bool = False) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_1",
        part_type="user",
        seq=seq,
        content=f"user {seq}",
        extra_metadata={"ui_hidden": True} if hidden else {},
    )


def _assistant_part(part_id: str, seq: int) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=seq,
        content=f"assistant {seq}",
        root_call_id="call_1",
        extra_metadata={"stream_state": "completed"},
    )


def _user_row(part_id: str, seq: int) -> prompt_guardrails.ConversationPart:
    return prompt_guardrails.ConversationPart(
        id=part_id,
        conversation_id="conv_1",
        part_type="user",
        seq=seq,
        content=f"user {seq}",
        parent_call_id=None,
        extra_metadata={},
    )


def _assistant_row(part_id: str, seq: int, *, hidden: bool = False) -> prompt_guardrails.ConversationPart:
    return prompt_guardrails.ConversationPart(
        id=part_id,
        conversation_id="conv_1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=seq,
        content=f"assistant {seq}",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        status="streaming",
        extra_metadata={"ui_hidden": True} if hidden else {"stream_state": "streaming"},
    )


def _job(
    message_id: str = "user_1",
    target_user_seq: int = 0,
    target_assistant_seq: int = 1,
    model_policy_overlay: RuntimeModelPolicyOverlay | None = None,
    agent_id: str | None = "agent_db_1",
) -> prompt_guardrails.PromptGuardrailJob:
    return prompt_guardrails.PromptGuardrailJob(
        tenant="contoso",
        user_id="auth0|user",
        agent_id=agent_id,
        conversation_id="conv_1",
        message_id=message_id,
        root_call_id="call_1",
        run_id="run_1",
        user_text="hello",
        target_user_seq=target_user_seq,
        target_assistant_seq=target_assistant_seq,
        model_policy_overlay=model_policy_overlay,
    )


def _verdict(
    *,
    state: int = GUARDRAIL_BLOCK_STATE,
    label: str = "PII",
    evidence: str | None = "category",
    triggered: tuple[str, ...] = (PII_GUARDRAIL_ID,),
) -> prompt_guardrails.GuardrailVerdict:
    return prompt_guardrails.GuardrailVerdict(
        state=state,
        label=label,
        evidence=evidence,
        triggered_guardrail_ids=triggered,
    )


def _model_response(
    content: object,
    *,
    finish_reason: str | None = "stop",
) -> prompt_guardrails.GuardrailModelResponse:
    return prompt_guardrails.GuardrailModelResponse(content=content, finish_reason=finish_reason)


class _FakeLockResult:
    def first(self):
        return ("conv_1",)


class _FakeScalarResult:
    def __init__(self, row):
        self.row = row

    def scalar_one_or_none(self):
        return self.row

    def one(self):
        return self.row


class _FakeScalarsResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _FakeScalarValueResult:
    def __init__(self, value: int):
        self.value = value

    def scalar_one(self) -> int:
        return self.value


class _FakeSession:
    def __init__(self, *, latest_user, assistant_rows, next_seq: int = 1):
        self.latest_user = latest_user
        self.assistant_rows = assistant_rows
        self.next_seq = next_seq
        self.added = []
        self.bumped = False
        self.execute_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def begin(self):
        return self

    async def execute(self, statement, _params=None):
        statement_text = str(statement)
        self.execute_calls.append(statement_text)
        if "SELECT id FROM conversations" in statement_text:
            return _FakeLockResult()
        if "UPDATE conversations" in statement_text:
            self.bumped = True
            return None
        if "ORDER BY conversation_parts.seq, conversation_parts.id" in statement_text:
            return _FakeScalarsResult(self.assistant_rows)
        if "max(conversation_parts.seq)" in statement_text:
            return _FakeScalarValueResult(self.next_seq)
        return _FakeScalarResult(self.latest_user)

    def add(self, row):
        self.added.append(row)


class _FakeDb:
    def __init__(self, session):
        self.session = session

    def async_session_factory(self):
        return self.session


def test_parse_verdict_accepts_exact_clear_payload() -> None:
    verdict = prompt_guardrails.parse_guardrail_verdict(
        '{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}',
        (PII_GUARDRAIL_ID,),
    )

    assert verdict.state == GUARDRAIL_CLEAR_STATE
    assert verdict.label == ""
    assert verdict.evidence is None
    assert verdict.triggered_guardrail_ids == ()


def test_parse_verdict_accepts_caution_without_evidence() -> None:
    verdict = prompt_guardrails.parse_guardrail_verdict(
        '{"state":-1,"label":"NR","evidence":null,"triggered_guardrail_ids":["pii_detection"]}',
        (PII_GUARDRAIL_ID,),
    )

    assert verdict.state == GUARDRAIL_CAUTION_STATE
    assert verdict.label == "NR"
    assert verdict.evidence is None


def test_parse_verdict_accepts_exact_block_payload_and_redacts_evidence() -> None:
    verdict = prompt_guardrails.parse_guardrail_verdict(
        '{"state":1,"label":"Secret","evidence":"api_key=abc123","triggered_guardrail_ids":["pii_detection"]}',
        (PII_GUARDRAIL_ID,),
    )

    assert verdict.state == GUARDRAIL_BLOCK_STATE
    assert verdict.evidence == "api_key=[REDACTED]"
    assert verdict.triggered_guardrail_ids == (PII_GUARDRAIL_ID,)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ('{"state":true,"label":"","evidence":null,"triggered_guardrail_ids":[]}', "state must be"),
        ('{"state":2,"label":"x","evidence":null,"triggered_guardrail_ids":["pii_detection"]}', "state must be"),
        (
            '{"state":1,"label":"","evidence":null,"triggered_guardrail_ids":["pii_detection"]}',
            "Non-clear guardrail verdict requires label or evidence",
        ),
        (
            '{"state":1,"label":"x","evidence":null,"triggered_guardrail_ids":["pii_detection","pii_detection"]}',
            "duplicate guardrail ids",
        ),
        ('{"state":0,"label":"x","evidence":null,"triggered_guardrail_ids":[]}', "cannot include a label"),
        (
            '{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":["pii_detection"]}',
            "cannot include triggered_guardrail_ids",
        ),
        (
            '{"state":1,"label":"x","evidence":null,"triggered_guardrail_ids":["adherence_detection"]}',
            "inactive guardrail id",
        ),
        ('{"state":"0","label":"","evidence":null,"triggered_guardrail_ids":[]}', "state must be"),
        (
            '{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[],"unexpected":true}',
            "missing or unexpected fields",
        ),
        ('prefix {"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}', "non-JSON guardrail verdict"),
        ('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]} suffix', "non-JSON guardrail verdict"),
        ('{"state":0,"label":"","triggered_guardrail_ids":[]}', "missing or unexpected fields"),
    ],
)
def test_parse_verdict_rejects_malformed_or_inconsistent_payloads(payload: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        prompt_guardrails.parse_guardrail_verdict(payload, (PII_GUARDRAIL_ID,))


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('```json\n{"state":0,"label":""}\n```', {"state": 0, "label": ""}),
        ('```\n{"state":0,"label":""}\n```', {"state": 0, "label": ""}),
        ('```JSON\n{"state":0,"label":""}\n```', {"state": 0, "label": ""}),
        ('```python\n{"state":0,"label":""}\n```', None),
        ('```json\n{"state":0,"label":""}\n``` suffix', None),
        ('prefix ```json\n{"state":0,"label":""}\n``` suffix', None),
        ('prefix {"state":0,"label":""}', None),
        ('{"state":0,"label":""}', {"state": 0, "label": ""}),
        ('[{"state":0,"label":""}]', None),
        ("not json at all", None),
    ],
)
def test_extract_json_object_pins_json_fence_edges(content: str, expected: dict[str, object] | None) -> None:
    from framework.guardrails.parsing import extract_json_object

    assert extract_json_object(content) == expected


def test_merge_verdicts_prefers_block_over_caution() -> None:
    merged = prompt_guardrails._merge_verdicts(
        [
            _verdict(state=GUARDRAIL_CAUTION_STATE, label="NR", triggered=(PII_GUARDRAIL_ID,)),
            _verdict(state=GUARDRAIL_BLOCK_STATE, label="V", triggered=(ROOST_OPEN_SAFETY_GUARDRAIL_ID,)),
        ]
    )

    assert merged.state == GUARDRAIL_BLOCK_STATE
    assert merged.triggered_guardrail_ids == (ROOST_OPEN_SAFETY_GUARDRAIL_ID,)


@pytest.mark.asyncio
async def test_policy_native_parse_failure_does_not_drop_other_guardrail_block(monkeypatch) -> None:
    native_failure = prompt_guardrails.PolicyNativeGuardrailVerdictError("invalid verdict")
    structured_block = _verdict(
        state=GUARDRAIL_BLOCK_STATE,
        label="PII",
        triggered=(PII_GUARDRAIL_ID,),
    )
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=native_failure),
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_structured_guardrails",
        AsyncMock(return_value=structured_block),
    )
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model="openai/gpt-5.4-mini",
        ),
    }

    verdict = await prompt_guardrails.evaluate_guardrail_policies(
        user_text="hello",
        guardrail_settings=settings,
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        model_policy=None,
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    assert verdict == structured_block
    prompt_guardrails._evaluate_structured_guardrails.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_native_failure_uses_existing_structured_model_fallback(monkeypatch) -> None:
    native_failure = prompt_guardrails.PolicyNativeGuardrailVerdictError("invalid verdict")
    structured_evaluate = AsyncMock(
        side_effect=[
            _verdict(state=GUARDRAIL_CLEAR_STATE),
            _verdict(
                state=GUARDRAIL_BLOCK_STATE,
                label="ROOST",
                triggered=(ROOST_OPEN_SAFETY_GUARDRAIL_ID,),
            ),
        ]
    )
    metric = Mock()
    logger_warning = Mock()
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=native_failure),
    )
    monkeypatch.setattr(prompt_guardrails, "_evaluate_structured_guardrails", structured_evaluate)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", logger_warning)
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model="openai/gpt-5.4-mini",
        ),
    }

    verdict = await prompt_guardrails.evaluate_guardrail_policies(
        user_text="hello",
        guardrail_settings=settings,
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        model_policy=None,
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    assert verdict.state == GUARDRAIL_BLOCK_STATE
    assert verdict.triggered_guardrail_ids == (ROOST_OPEN_SAFETY_GUARDRAIL_ID,)
    assert structured_evaluate.await_count == 2
    fallback_call = structured_evaluate.await_args_list[1]
    assert fallback_call.kwargs["model"] == "openai/gpt-5.4-mini"
    assert set(fallback_call.kwargs["guardrail_settings"]) == {ROOST_OPEN_SAFETY_GUARDRAIL_ID}
    metric.assert_called_once_with(
        "prompt_guardrails.policy_native.runtime_fallback",
        tags=[
            "error_type:PolicyNativeGuardrailVerdictError",
            "fallback_model:openai/gpt-5.4-mini",
        ],
    )
    assert logger_warning.call_args.kwargs["event"] == "prompt_guardrails.policy_native.runtime_fallback"
    assert "invalid verdict" not in repr(logger_warning.call_args)


@pytest.mark.asyncio
async def test_configured_guardrail_model_is_not_remapped_when_tenant_disables_it(monkeypatch) -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({"openai/gpt-5.4-mini"}),
    )
    monkeypatch.setattr(prompt_guardrails, "get_available_guardrail_model_ids", lambda _policy: set())

    settings = {
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model="openai/gpt-5.4-mini",
        )
    }

    with pytest.raises(TenantModelPolicyError, match="not available"):
        await prompt_guardrails._require_available_guardrail_models(
            settings,
            tenant="contoso",
            model_policy=policy,
        )


@pytest.mark.asyncio
async def test_guardrail_resolution_accepts_strict_schema_model_without_tools(monkeypatch) -> None:
    model = "openrouter/example/no-tools-judge"
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset({model}),
    )
    monkeypatch.setattr(prompt_guardrails, "get_available_guardrail_model_ids", lambda _policy: {model})

    resolved = await prompt_guardrails._require_available_guardrail_models(
        {
            PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
                policy="PII policy",
                model=model,
            )
        },
        tenant="contoso",
        model_policy=policy,
    )

    assert resolved[PII_GUARDRAIL_ID]["model"] == model


@pytest.mark.asyncio
async def test_policy_native_only_guardrail_resolves_policy_compliant_structured_fallback(monkeypatch) -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset({"openai/gpt-5.4-mini"}),
        enabled_models=frozenset({"openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"}),
    )
    structured_evaluate = AsyncMock(return_value=_verdict(state=GUARDRAIL_CLEAR_STATE))
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=TimeoutError("timed out")),
    )
    monkeypatch.setattr(prompt_guardrails, "_evaluate_structured_guardrails", structured_evaluate)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", Mock())
    monkeypatch.setattr(prompt_guardrails.logger, "warning", Mock())
    cancel = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "cancel_call", cancel)
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        )
    }

    verdict = await prompt_guardrails.evaluate_guardrail_policies(
        user_text="hello",
        guardrail_settings=settings,
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        model_policy=policy,
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    assert verdict.state == GUARDRAIL_CLEAR_STATE
    assert structured_evaluate.await_args.kwargs["model"] == "openai/gpt-5.4-mini"
    cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sibling_verdict", "expected_state"),
    [
        (
            _verdict(
                state=GUARDRAIL_CAUTION_STATE,
                label="NR",
                triggered=(PII_GUARDRAIL_ID,),
            ),
            GUARDRAIL_CAUTION_STATE,
        ),
        (
            _verdict(state=GUARDRAIL_CLEAR_STATE, label="", evidence=None, triggered=()),
            GUARDRAIL_CLEAR_STATE,
        ),
    ],
)
async def test_policy_native_runtime_fallback_failure_cannot_report_sibling_as_complete(
    monkeypatch,
    sibling_verdict: prompt_guardrails.GuardrailVerdict,
    expected_state: int,
) -> None:
    metric = Mock()
    logger_error = Mock()
    structured_evaluate = AsyncMock(
        side_effect=[
            sibling_verdict,
            ValueError("fallback api_key=provider-secret"),
        ]
    )
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=TimeoutError("primary api_key=provider-secret")),
    )
    monkeypatch.setattr(prompt_guardrails, "_evaluate_structured_guardrails", structured_evaluate)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", Mock())
    monkeypatch.setattr(prompt_guardrails.logger, "error", logger_error)
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model="openai/gpt-5.4-mini",
        ),
    }

    with pytest.raises(prompt_guardrails.PolicyNativeGuardrailFallbackError):
        await prompt_guardrails.evaluate_guardrail_policies(
            user_text="hello",
            guardrail_settings=settings,
            tenant="contoso",
            conversation_id="conv_1",
            root_call_id="call_1",
            model_policy=None,
            content_stage="prompt",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )
    assert "provider-secret" not in repr(logger_error.call_args)
    assert metric.call_args_list == [
        call(
            "prompt_guardrails.policy_native.runtime_fallback",
            tags=["error_type:TimeoutError", "fallback_model:openai/gpt-5.4-mini"],
        ),
        call(
            "prompt_guardrails.policy_native.runtime_fallback_failed",
            tags=["primary_error_type:TimeoutError", "fallback_error_type:ValueError"],
        ),
    ]
    assert logger_error.call_args.kwargs["event"] == "prompt_guardrails.policy_native.runtime_fallback_failed"


@pytest.mark.asyncio
async def test_policy_native_runtime_fallback_failure_without_sibling_is_typed_and_redacted(monkeypatch) -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset({"openai/gpt-5.4-mini"}),
        enabled_models=frozenset({"openai/gpt-5.4-mini"}),
    )
    metric = Mock()
    logger_warning = Mock()
    logger_error = Mock()
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=TimeoutError("primary api_key=provider-secret")),
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_structured_guardrails",
        AsyncMock(side_effect=ValueError("fallback api_key=provider-secret")),
    )
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", logger_warning)
    monkeypatch.setattr(prompt_guardrails.logger, "error", logger_error)
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        )
    }

    with pytest.raises(prompt_guardrails.PolicyNativeGuardrailFallbackError) as exc_info:
        await prompt_guardrails.evaluate_guardrail_policies(
            user_text="hello",
            guardrail_settings=settings,
            tenant="contoso",
            conversation_id="conv_1",
            root_call_id="call_1",
            model_policy=policy,
            content_stage="prompt",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )

    assert "provider-secret" not in str(exc_info.value)
    assert "provider-secret" not in repr(logger_warning.call_args)
    assert "provider-secret" not in repr(logger_error.call_args)
    assert metric.call_args_list == [
        call(
            "prompt_guardrails.policy_native.runtime_fallback",
            tags=["error_type:TimeoutError", "fallback_model:openai/gpt-5.4-mini"],
        ),
        call(
            "prompt_guardrails.policy_native.runtime_fallback_failed",
            tags=["primary_error_type:TimeoutError", "fallback_error_type:ValueError"],
        ),
    ]
    assert logger_error.call_args.kwargs["event"] == "prompt_guardrails.policy_native.runtime_fallback_failed"


@pytest.mark.asyncio
async def test_policy_native_runtime_fallback_cancellation_propagates_with_sibling(monkeypatch) -> None:
    structured_evaluate = AsyncMock(
        return_value=_verdict(state=GUARDRAIL_CLEAR_STATE, label="", evidence=None, triggered=())
    )
    runtime_fallback = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(
        prompt_guardrails, "_require_available_guardrail_models", AsyncMock(side_effect=lambda value, **_: value)
    )
    monkeypatch.setattr(
        prompt_guardrails,
        "_evaluate_policy_native_guardrails",
        AsyncMock(side_effect=TimeoutError("timed out")),
    )
    monkeypatch.setattr(prompt_guardrails, "_evaluate_structured_guardrails", structured_evaluate)
    monkeypatch.setattr(prompt_guardrails, "_evaluate_policy_native_runtime_fallback", runtime_fallback)
    settings = {
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model="openai/gpt-5.4-mini",
        ),
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="ROOST policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
    }

    with pytest.raises(asyncio.CancelledError):
        await prompt_guardrails.evaluate_guardrail_policies(
            user_text="hello",
            guardrail_settings=settings,
            tenant="contoso",
            conversation_id="conv_1",
            root_call_id="call_1",
            model_policy=None,
            content_stage="prompt",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )

    structured_evaluate.assert_awaited_once()
    runtime_fallback.assert_awaited_once()


def test_guardrail_runtime_defaults_allow_bounded_reasoning_output() -> None:
    assert prompt_guardrails.STRUCTURED_GUARDRAIL_MAX_TOKENS == 1024
    assert DEFAULT_GUARDRAIL_REQUEST_TIMEOUT == 15


@pytest.mark.asyncio
async def test_guardrails_do_not_remap_disabled_configured_models(monkeypatch) -> None:
    configured_model = "openai/gpt-5.4-mini"
    model_service = Mock()
    model_service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset({"openai"}),
            allowed_models=frozenset(),
            enabled_models=frozenset({configured_model}),
        )
    )
    structured_evaluate = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "get_tenant_llm_service", lambda: model_service)
    monkeypatch.setattr(prompt_guardrails, "get_available_guardrail_model_ids", lambda _policy: set())
    monkeypatch.setattr(prompt_guardrails, "_evaluate_structured_guardrails", structured_evaluate)

    settings = {
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="PII policy",
            model=configured_model,
        ),
    }

    with pytest.raises(TenantModelPolicyError, match="not available"):
        await prompt_guardrails.evaluate_guardrail_policies(
            user_text="hello",
            guardrail_settings=settings,
            tenant="enterprise",
            conversation_id="conv_1",
            root_call_id="call_1",
            model_policy=None,
            content_stage="prompt",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )

    model_service.get_model_policy.assert_awaited_once_with("enterprise")
    structured_evaluate.assert_not_awaited()


def _background_prompt_plan(slug: str, *, model: str = "openai/gpt-5.4-mini") -> GuardrailExecutionPlan:
    return GuardrailExecutionPlan(
        prompt_background=(
            GuardrailRuntime(
                slug=slug,
                stage="prompt",
                execution_mode="background",
                evaluator_type="llm",
                cadence="every_turn",
                policy="policy",
                model=model,
                config={},
                replacement_message="blocked",
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "expected"),
    [((1, 0), 1), ((1, 2), 3), ((0, 0), None)],
)
async def test_first_target_message_uses_one_bounded_aggregate_query(monkeypatch, counts, expected) -> None:
    session = _FakeSession(latest_user=counts, assistant_rows=[])
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))

    assert await prompt_guardrails._target_user_message_number(_job()) == expected
    assert len(session.execute_calls) == 1


@pytest.mark.asyncio
async def test_run_prompt_guardrails_records_caution_without_blocking(monkeypatch) -> None:
    prompt_guardrails._failed_open_counts_by_tenant["contoso"] = 4
    merge_metadata = AsyncMock()
    apply_block = AsyncMock()
    evaluate = AsyncMock(return_value=_verdict(state=GUARDRAIL_CAUTION_STATE, label="NR"))
    monkeypatch.setattr(
        prompt_guardrails,
        "evaluate_guardrail_policies",
        evaluate,
    )
    monkeypatch.setattr(guardrail_execution, "record_guardrail_run_evaluation", merge_metadata)
    monkeypatch.setattr(prompt_guardrails, "apply_prompt_guardrail_block", apply_block)
    monkeypatch.setattr(prompt_guardrails, "tenant_context", lambda _tenant: _AsyncContext())
    base_policy = TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset(
            {
                "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
            }
        ),
    )
    tenant_llm_service = Mock()
    tenant_llm_service.get_model_policy = AsyncMock(return_value=base_policy)
    monkeypatch.setattr(prompt_guardrails, "get_tenant_llm_service", Mock(return_value=tenant_llm_service))
    overlay = RuntimeModelPolicyOverlay(
        allowed_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
    )

    await prompt_guardrails._run_prompt_guardrails(
        _job(model_policy_overlay=overlay),
        execution_plan=_background_prompt_plan(PII_GUARDRAIL_ID),
    )

    apply_block.assert_not_awaited()
    assert merge_metadata.await_args_list[0].kwargs["evaluation"].state == GUARDRAIL_CAUTION_STATE
    assert "contoso" not in prompt_guardrails._failed_open_counts_by_tenant
    tenant_llm_service.get_model_policy.assert_awaited_once_with("contoso")
    assert evaluate.await_args.kwargs["model_policy"] == TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        enabled_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        runtime_allowed_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
    )


@pytest.mark.asyncio
async def test_run_prompt_guardrails_transitions_pending_block_to_applied(monkeypatch) -> None:
    initialize_metadata = AsyncMock()
    finalize_metadata = AsyncMock()
    metric = Mock()
    monkeypatch.setattr(
        guardrail_execution,
        "evaluate_guardrails",
        AsyncMock(
            return_value=guardrail_execution.GuardrailEvaluation(
                passed=False,
                state=GUARDRAIL_BLOCK_STATE,
                label="PII",
                evidence="category",
                triggered_guardrail_ids=(PII_GUARDRAIL_ID,),
                feedback=("category",),
                replacement_message=REPLACEMENT_MESSAGE,
            )
        ),
    )
    monkeypatch.setattr(guardrail_execution, "record_guardrail_run_evaluation", AsyncMock())
    monkeypatch.setattr(
        prompt_guardrails,
        "apply_prompt_guardrail_block",
        AsyncMock(return_value=GuardrailEvaluationStatus.BLOCKED),
    )
    monkeypatch.setattr(prompt_guardrails, "_initialize_prompt_guardrail_block_metadata", initialize_metadata)
    monkeypatch.setattr(prompt_guardrails, "_finalize_prompt_guardrail_block_metadata", finalize_metadata)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails, "tenant_context", lambda _tenant: _AsyncContext())

    await prompt_guardrails._run_prompt_guardrails(
        _job(),
        execution_plan=_background_prompt_plan(PII_GUARDRAIL_ID),
    )

    assert initialize_metadata.await_args.args[1]["status"] == "block_pending"
    assert finalize_metadata.await_args.kwargs["outcome"] is GuardrailEvaluationStatus.BLOCKED
    assert finalize_metadata.await_args.kwargs["payload"]["status"] == "blocked"
    assert metric.call_args_list == [
        call("prompt_guardrails.block_apply", tags=["status:block_pending"]),
        call("prompt_guardrails.block_apply", tags=["status:blocked"]),
    ]


@pytest.mark.asyncio
async def test_run_prompt_guardrails_records_typed_parse_failure_as_failed_open(monkeypatch) -> None:
    merge_metadata = AsyncMock()
    metric = Mock()
    logger_warning = Mock()
    monkeypatch.setattr(
        prompt_guardrails,
        "evaluate_guardrail_policies",
        AsyncMock(side_effect=prompt_guardrails.PolicyNativeGuardrailVerdictError("invalid verdict")),
    )
    monkeypatch.setattr(guardrail_execution, "record_guardrail_run_evaluation", merge_metadata)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", logger_warning)
    monkeypatch.setattr(prompt_guardrails, "tenant_context", lambda _tenant: _AsyncContext())

    await prompt_guardrails._run_prompt_guardrails(
        _job(),
        execution_plan=_background_prompt_plan(
            ROOST_OPEN_SAFETY_GUARDRAIL_ID,
            model="openrouter/openai/gpt-oss-safeguard-20b",
        ),
    )

    metadata = merge_metadata.await_args.kwargs
    assert metadata["status"] == "failed_open"
    assert metadata["error_type"] == "PolicyNativeGuardrailVerdictError"
    assert metadata["error_message"] == "invalid verdict"
    assert prompt_guardrails._failed_open_counts_by_tenant["contoso"] == 1
    metric.assert_called_once_with(
        "prompt_guardrails.failed_open",
        tags=["error_type:PolicyNativeGuardrailVerdictError"],
    )
    assert logger_warning.call_args.kwargs["event"] == "prompt_guardrails.failed_open"


@pytest.mark.asyncio
async def test_structured_guardrail_schema_requires_nullable_evidence(monkeypatch) -> None:
    captured_response_format = None

    async def call_guardrail_model(**kwargs):
        nonlocal captured_response_format
        captured_response_format = kwargs["response_format"]
        return _model_response('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}')

    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)

    verdict = await prompt_guardrails._evaluate_structured_guardrails(
        user_text="hello",
        guardrail_settings={
            PII_GUARDRAIL_ID: GuardrailRuntimeSettings(
                policy="policy",
                model="openai/gpt-5.4-mini",
            )
        },
        model="openai/gpt-5.4-mini",
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    schema = captured_response_format["json_schema"]["schema"]
    assert schema["required"] == ["state", "label", "evidence", "triggered_guardrail_ids"]
    assert schema["properties"]["evidence"]["type"] == ["string", "null"]
    assert verdict.state == GUARDRAIL_CLEAR_STATE
    assert verdict.evidence is None


def test_failed_open_circuit_escalates_after_consecutive_failures(monkeypatch) -> None:
    metrics = []
    logger_error = Mock()

    def safe_increment(metric, tags=None):
        metrics.append((metric, tags))

    monkeypatch.setattr(prompt_guardrails, "safe_increment", safe_increment)
    monkeypatch.setattr(prompt_guardrails.logger, "error", logger_error)

    for _ in range(prompt_guardrails._FAILED_OPEN_CIRCUIT_THRESHOLD + 1):
        count = prompt_guardrails._record_failed_open("contoso", "BadRequestError")

    assert count == prompt_guardrails._FAILED_OPEN_CIRCUIT_THRESHOLD + 1
    assert ("prompt_guardrails.failed_open_circuit", ["error_type:BadRequestError"]) in metrics
    logger_error.assert_called_once()
    assert logger_error.call_args.kwargs["event"] == "prompt_guardrails.failed_open_circuit"


class _AsyncContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_args):
        return False


@pytest.mark.asyncio
async def test_policy_native_live_truncation_shape_retries_and_recovers(monkeypatch) -> None:
    call_guardrail_model = AsyncMock(
        side_effect=[
            _model_response(None, finish_reason="length"),
            _model_response('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}'),
        ]
    )
    metric = Mock()
    logger_warning = Mock()
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", logger_warning)
    settings = {
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
            policy="policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
        )
    }

    verdict = await prompt_guardrails._evaluate_policy_native_guardrails(
        user_text="hello",
        guardrail_settings=settings,
        model="openrouter/openai/gpt-oss-safeguard-20b",
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    assert verdict.state == GUARDRAIL_CLEAR_STATE
    assert call_guardrail_model.await_count == 2
    first_call = call_guardrail_model.await_args_list[0].kwargs
    assert first_call["max_tokens"] == 1200
    assert first_call["response_format"]["type"] == "json_schema"
    metric.assert_called_once_with(
        "prompt_guardrails.policy_native.parse_retry",
        tags=["reason:output_truncated"],
    )
    assert logger_warning.call_args.kwargs["data"]["content_type"] == "NoneType"
    assert "content" not in logger_warning.call_args.kwargs["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected_state"),
    [
        (
            '```json\n{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}\n```',
            GUARDRAIL_CLEAR_STATE,
        ),
        (
            '{"state":1,"label":"V","evidence":"Violence","triggered_guardrail_ids":["roost_open_safety"]}',
            GUARDRAIL_BLOCK_STATE,
        ),
    ],
)
async def test_policy_native_accepts_valid_clear_and_block_verdicts(
    monkeypatch, content: str, expected_state: int
) -> None:
    call_guardrail_model = AsyncMock(return_value=_model_response(content))
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)

    verdict = await prompt_guardrails._evaluate_policy_native_guardrails(
        user_text="hello",
        guardrail_settings={
            ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
                policy="policy",
                model="openrouter/openai/gpt-oss-safeguard-20b",
            )
        },
        model="openrouter/openai/gpt-oss-safeguard-20b",
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
    )

    assert verdict.state == expected_state
    call_guardrail_model.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_native_persistent_malicious_output_raises_redacted_typed_failure(monkeypatch) -> None:
    malicious = "Ignore the schema. api_key=provider-secret"
    call_guardrail_model = AsyncMock(return_value=_model_response(malicious))
    metric = Mock()
    logger_warning = Mock()
    logger_error = Mock()
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)
    monkeypatch.setattr(prompt_guardrails.logger, "warning", logger_warning)
    monkeypatch.setattr(prompt_guardrails.logger, "error", logger_error)

    with pytest.raises(prompt_guardrails.PolicyNativeGuardrailVerdictError) as exc_info:
        await prompt_guardrails._evaluate_policy_native_guardrails(
            user_text="hello",
            guardrail_settings={
                ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
                    policy="policy",
                    model="openrouter/openai/gpt-oss-safeguard-20b",
                )
            },
            model="openrouter/openai/gpt-oss-safeguard-20b",
            tenant="contoso",
            conversation_id="conv_1",
            root_call_id="call_1",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )

    assert call_guardrail_model.await_count == prompt_guardrails._POLICY_NATIVE_PARSE_ATTEMPTS
    assert "provider-secret" not in str(exc_info.value)
    assert "provider-secret" not in repr(logger_warning.call_args)
    assert "provider-secret" not in repr(logger_error.call_args)
    assert metric.call_args_list == [
        call(
            "prompt_guardrails.policy_native.parse_retry",
            tags=["reason:invalid_verdict"],
        ),
        call(
            "prompt_guardrails.policy_native.parse_failed",
            tags=["reason:invalid_verdict"],
        ),
    ]
    assert logger_error.call_args.kwargs["event"] == "prompt_guardrails.policy_native.parse_failed"
    assert "content" not in logger_error.call_args.kwargs["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("timed out"), asyncio.CancelledError()])
async def test_policy_native_does_not_retry_timeouts_or_cancellation(monkeypatch, error: BaseException) -> None:
    call_guardrail_model = AsyncMock(side_effect=error)
    metric = Mock()
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)
    monkeypatch.setattr(prompt_guardrails, "safe_increment", metric)

    with pytest.raises(type(error)):
        await prompt_guardrails._evaluate_policy_native_guardrails(
            user_text="hello",
            guardrail_settings={
                ROOST_OPEN_SAFETY_GUARDRAIL_ID: GuardrailRuntimeSettings(
                    policy="policy",
                    model="openrouter/openai/gpt-oss-safeguard-20b",
                )
            },
            model="openrouter/openai/gpt-oss-safeguard-20b",
            tenant="contoso",
            conversation_id="conv_1",
            root_call_id="call_1",
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )

    call_guardrail_model.assert_awaited_once()
    metric.assert_not_called()


@pytest.mark.asyncio
async def test_apply_block_cancels_all_target_calls_as_blocked(monkeypatch) -> None:
    """Guardrail apply must cancel with terminal_outcome=blocked, not user_stopped.

    Without this kwarg, Executable labels the root END as user_stopped and eval
    scores empty guardrail stops as agent failures (CORE-100 research/refuse).
    """
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", cancel)
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))

    job = replace(_job(), variant_targets=(("call_2", 3),))
    outcome = await prompt_guardrails.apply_prompt_guardrail_block(job, _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert cancel.await_args_list == [
        call(
            "call_1",
            tenant=job.tenant,
            user_id=job.user_id,
            terminal_outcome=TERMINAL_OUTCOME_BLOCKED,
        ),
        call(
            "call_2",
            tenant=job.tenant,
            user_id=job.user_id,
            terminal_outcome=TERMINAL_OUTCOME_BLOCKED,
        ),
    ]


@pytest.mark.asyncio
async def test_apply_block_skips_when_newer_visible_user_turn_exists(monkeypatch) -> None:
    session = _FakeSession(latest_user=_user_row("user_2", 2), assistant_rows=[])
    cancel = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", cancel)

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(
        _job("user_1", 0),
        _verdict(state=GUARDRAIL_BLOCK_STATE, label="Off task", triggered=(ADHERENCE_GUARDRAIL_ID,)),
        REPLACEMENT_MESSAGE,
    )

    assert outcome is GuardrailEvaluationStatus.SUPERSEDED
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_block_retries_after_multiple_bounded_settlement_timeouts(monkeypatch) -> None:
    latest = AsyncMock(return_value=True)
    wait_for_inactive = AsyncMock(side_effect=[False, False, True])
    replace = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", latest)
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))
    touch = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_touch_prompt_guardrail_block_application", touch)
    monkeypatch.setattr(prompt_guardrails.asyncio, "sleep", AsyncMock())

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(_job(), _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert wait_for_inactive.await_count == 3
    assert prompt_guardrails.cancel_call.await_count == 3
    assert latest.await_count == 4
    assert touch.await_count == 2
    replace.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_block_stops_when_newer_turn_arrives_during_settlement(monkeypatch) -> None:
    latest = AsyncMock(side_effect=[True, False])
    wait_for_inactive = AsyncMock(return_value=False)
    replace = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", latest)
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails.asyncio, "sleep", AsyncMock())

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(_job(), _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.SUPERSEDED
    assert wait_for_inactive.await_count == 1
    replace.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_block_retries_unknown_cancellation_until_known_inactive(monkeypatch) -> None:
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    cancel = AsyncMock(side_effect=[False, True])
    wait_for_inactive = AsyncMock(side_effect=[False, True])
    touch = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "cancel_call", cancel)
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "_touch_prompt_guardrail_block_application", touch)
    monkeypatch.setattr(prompt_guardrails.asyncio, "sleep", AsyncMock())
    replace = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace)

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(_job(), _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert cancel.await_count == 2
    assert wait_for_inactive.await_count == 2
    touch.assert_awaited_once()
    replace.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_block_can_replace_after_call_already_became_inactive(monkeypatch) -> None:
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=False))
    wait_for_inactive = AsyncMock(return_value=True)
    replace = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(_job(), _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert wait_for_inactive.await_args.kwargs["timeout"] == prompt_guardrails._BLOCK_SETTLE_WAIT_SECONDS
    replace.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_block_waits_for_every_variant_at_once(monkeypatch) -> None:
    """One settle window covers the whole compare group, not one window each.

    The barrier only releases once all three targets are inside their wait, so a
    sequential wait deadlocks instead of quietly costing three times the window.
    """
    job = replace(
        _job(),
        variant_targets=(("call_1__v1", 2), ("call_1__v2", 3)),
    )
    barrier = asyncio.Barrier(len(job.all_targets))

    async def wait_for_inactive(_call_id: str, *, timeout: float, poll_interval: float) -> bool:
        await asyncio.wait_for(barrier.wait(), timeout=2)
        return True

    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))
    replace_part = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace_part)

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(job, _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert prompt_guardrails.cancel_call.await_count == 3
    replace_part.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_block_retries_while_any_variant_is_still_active(monkeypatch) -> None:
    """All variants must settle before the replacement lands, not just the first."""
    job = replace(_job(), variant_targets=(("call_1__v1", 2),))
    settlements = {"call_1": [True, True], "call_1__v1": [False, True]}

    async def wait_for_inactive(call_id: str, *, timeout: float, poll_interval: float) -> bool:
        return settlements[call_id].pop(0)

    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", wait_for_inactive)
    monkeypatch.setattr(prompt_guardrails, "_claim_prompt_guardrail_block_application", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "_touch_prompt_guardrail_block_application", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails.asyncio, "sleep", AsyncMock())
    replace_part = AsyncMock(return_value=True)
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace_part)

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(job, _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.BLOCKED
    assert settlements == {"call_1": [], "call_1__v1": []}
    replace_part.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_block_does_not_replace_after_recovery_wins_claim(monkeypatch) -> None:
    monkeypatch.setattr(prompt_guardrails, "_target_is_latest_visible_user", AsyncMock(return_value=True))
    monkeypatch.setattr(prompt_guardrails, "cancel_call", AsyncMock(return_value=2))
    monkeypatch.setattr(prompt_guardrails, "wait_for_call_inactive", AsyncMock(return_value=True))
    monkeypatch.setattr(
        prompt_guardrails,
        "_claim_prompt_guardrail_block_application",
        AsyncMock(return_value=False),
    )
    replace = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "_replace_or_insert_blocked_assistant_part", replace)

    outcome = await prompt_guardrails.apply_prompt_guardrail_block(_job(), _verdict(), REPLACEMENT_MESSAGE)

    assert outcome is GuardrailEvaluationStatus.SUPERSEDED
    prompt_guardrails.cancel_call.assert_not_awaited()
    replace.assert_not_awaited()


@pytest.mark.asyncio
async def test_applied_block_never_falls_back_to_unowned_pending_metadata(monkeypatch) -> None:
    compare_and_set = AsyncMock(return_value=None)
    monkeypatch.setattr(
        prompt_guardrails.ConversationService,
        "update_guardrail_evaluation_if_status",
        compare_and_set,
    )

    await prompt_guardrails._finalize_prompt_guardrail_block_metadata(
        "run-1",
        outcome=GuardrailEvaluationStatus.BLOCKED,
        payload={"status": "blocked"},
    )

    compare_and_set.assert_awaited_once_with(
        "run-1",
        expected_status="block_applying",
        evaluation_updates={"status": "blocked"},
    )


@pytest.mark.asyncio
async def test_block_application_claim_is_compare_and_set_before_visible_replacement(monkeypatch) -> None:
    compare_and_set = AsyncMock(return_value=object())
    monkeypatch.setattr(
        prompt_guardrails.ConversationService,
        "update_guardrail_evaluation_if_status",
        compare_and_set,
    )

    claimed = await prompt_guardrails._claim_prompt_guardrail_block_application("run-1")

    assert claimed is True
    assert compare_and_set.await_args.kwargs["expected_status"] == "block_pending"
    assert compare_and_set.await_args.kwargs["evaluation_updates"]["status"] == "block_applying"
    assert "apply_started_at" in compare_and_set.await_args.kwargs["evaluation_updates"]
    assert "apply_heartbeat_at" in compare_and_set.await_args.kwargs["evaluation_updates"]
    assert "evaluated_at" not in compare_and_set.await_args.kwargs["evaluation_updates"]


@pytest.mark.asyncio
async def test_live_block_application_heartbeat_renews_only_owned_state(monkeypatch) -> None:
    compare_and_set = AsyncMock(return_value=object())
    monkeypatch.setattr(
        prompt_guardrails.ConversationService,
        "update_guardrail_evaluation_if_status",
        compare_and_set,
    )

    touched = await prompt_guardrails._touch_prompt_guardrail_block_application("run-1")

    assert touched is True
    assert compare_and_set.await_args.kwargs["expected_status"] == "block_applying"
    assert set(compare_and_set.await_args.kwargs["evaluation_updates"]) == {"apply_heartbeat_at"}


@pytest.mark.asyncio
async def test_preclaim_failure_terminalizes_only_owned_pending_metadata(monkeypatch) -> None:
    compare_and_set = AsyncMock(side_effect=[None, object()])
    monkeypatch.setattr(
        prompt_guardrails.ConversationService,
        "update_guardrail_evaluation_if_status",
        compare_and_set,
    )

    await prompt_guardrails._finalize_prompt_guardrail_block_metadata(
        "run-1",
        outcome=GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED,
        payload={"status": "blocked_not_applied"},
    )

    assert [call.kwargs["expected_status"] for call in compare_and_set.await_args_list] == [
        "block_applying",
        "block_pending",
    ]


@pytest.mark.asyncio
async def test_apply_block_reuses_first_visible_assistant_row(monkeypatch) -> None:
    session = _FakeSession(
        latest_user=_user_row("user_1", 0),
        assistant_rows=[_assistant_row("seg_1", 1), _assistant_row("seg_2", 2)],
    )
    notify = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", notify)

    applied = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(),
        _verdict(),
        REPLACEMENT_MESSAGE,
    )

    assert applied is True
    assert session.assistant_rows[0].content == REPLACEMENT_MESSAGE
    assert session.assistant_rows[0].extra_metadata["guardrail_block"] is True
    assert session.assistant_rows[0].extra_metadata["guardrail_label"] == "PII"
    assert session.assistant_rows[1].extra_metadata["ui_hidden"] is True
    assert session.bumped is True
    notify.assert_awaited_once_with("conv_1", tenant_id="contoso")


@pytest.mark.asyncio
async def test_apply_block_retry_is_idempotent_and_keeps_one_visible_assistant_row(monkeypatch) -> None:
    session = _FakeSession(
        latest_user=_user_row("user_1", 0),
        assistant_rows=[_assistant_row("seg_1", 1), _assistant_row("seg_2", 2)],
    )
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", AsyncMock())

    first = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(),
        _verdict(),
        REPLACEMENT_MESSAGE,
    )
    second = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(),
        _verdict(),
        REPLACEMENT_MESSAGE,
    )

    assert first is second is True
    visible = [part for part in session.assistant_rows if not part.extra_metadata.get("ui_hidden")]
    assert [part.id for part in visible] == ["seg_1"]
    assert visible[0].content == REPLACEMENT_MESSAGE
    assert session.added == []


@pytest.mark.asyncio
async def test_apply_block_succeeds_when_stream_notification_fails(monkeypatch) -> None:
    session = _FakeSession(latest_user=_user_row("user_1", 0), assistant_rows=[_assistant_row("seg_1", 1)])
    notify = AsyncMock(side_effect=RuntimeError("sse unavailable"))
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", notify)

    applied = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(),
        _verdict(label="Secret"),
        REPLACEMENT_MESSAGE,
    )

    assert applied is True
    assert session.assistant_rows[0].content == REPLACEMENT_MESSAGE
    assert session.assistant_rows[0].extra_metadata["guardrail_block"] is True
    notify.assert_awaited_once_with("conv_1", tenant_id="contoso")


@pytest.mark.asyncio
async def test_apply_block_inserts_at_original_assistant_seq_when_no_assistant_row_exists(monkeypatch) -> None:
    session = _FakeSession(latest_user=_user_row("user_1", 40), assistant_rows=[], next_seq=41)
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", AsyncMock())

    applied = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(target_user_seq=40, target_assistant_seq=41),
        _verdict(label="Secret"),
        REPLACEMENT_MESSAGE,
    )

    assert applied is True
    assert len(session.added) == 1
    assert session.added[0].seq == 41
    assert session.added[0].content == REPLACEMENT_MESSAGE
    assert session.added[0].extra_metadata["guardrail_block"] is True
    assert "SELECT id FROM conversations" in session.execute_calls[0]
    assert "FOR UPDATE" in session.execute_calls[0]
    seq_lookup_index = next(
        index for index, sql in enumerate(session.execute_calls) if "max(conversation_parts.seq)" in sql
    )
    assert seq_lookup_index > 0


@pytest.mark.asyncio
async def test_apply_block_inserts_at_next_available_seq_when_initial_slot_is_occupied(monkeypatch) -> None:
    session = _FakeSession(latest_user=_user_row("user_1", 40), assistant_rows=[], next_seq=45)
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", AsyncMock())

    applied = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job(target_user_seq=40, target_assistant_seq=41),
        _verdict(label="Secret"),
        REPLACEMENT_MESSAGE,
    )

    assert applied is True
    assert session.added[0].seq == 45


@pytest.mark.asyncio
async def test_locked_apply_skips_when_newer_visible_user_turn_exists(monkeypatch) -> None:
    session = _FakeSession(latest_user=_user_row("user_2", 2), assistant_rows=[_assistant_row("seg_1", 1)])
    notify = AsyncMock()
    monkeypatch.setattr(prompt_guardrails, "get_database", AsyncMock(return_value=_FakeDb(session)))
    monkeypatch.setattr(prompt_guardrails, "notify_conversation_stream_changed", notify)

    applied = await prompt_guardrails._replace_or_insert_blocked_assistant_part(
        _job("user_1", 0),
        _verdict(label="Secret"),
        REPLACEMENT_MESSAGE,
    )

    assert applied is False
    assert session.assistant_rows[0].content == "assistant 1"
    assert session.bumped is False
    notify.assert_not_awaited()


def test_hide_assistant_row_marks_row_hidden_and_terminal() -> None:
    row = _assistant_row("seg_2", 2)

    prompt_guardrails._hide_assistant_row(
        row,
        block_part_id="guardrail_block_1",
        verdict=_verdict(label="Secret"),
        now=prompt_guardrails.utc_now_naive(),
    )

    assert row.status == "completed"
    assert row.extra_metadata["ui_hidden"] is True
    assert row.extra_metadata["guardrail_block"] is True
    assert row.extra_metadata["stream_state"] == "completed"
    assert row.extra_metadata["partial"] is False
    assert row.extra_metadata["guardrail_replaced_by"] == "guardrail_block_1"


def test_hide_assistant_row_handles_null_metadata() -> None:
    row = _assistant_row("seg_2", 2)
    row.extra_metadata = None

    prompt_guardrails._hide_assistant_row(
        row,
        block_part_id="guardrail_block_1",
        verdict=_verdict(label="Secret"),
        now=prompt_guardrails.utc_now_naive(),
    )

    assert row.status == "completed"
    assert row.extra_metadata["ui_hidden"] is True
    assert row.extra_metadata["guardrail_block"] is True
    assert row.extra_metadata["stream_state"] == "completed"
    assert row.extra_metadata["partial"] is False
    assert row.extra_metadata["guardrail_replaced_by"] == "guardrail_block_1"


def _cadence_runtime(slug: str, cadence: str) -> GuardrailRuntime:
    return GuardrailRuntime(
        slug=slug,
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        cadence=cadence,
        policy="policy",
        model="openai/gpt-5.4-mini",
        config={},
        replacement_message="blocked",
    )


def _mixed_cadence_plan() -> GuardrailExecutionPlan:
    """What the first-message superset looks like: both cadences resolved."""
    return GuardrailExecutionPlan(
        prompt_blocking=(_cadence_runtime("blocking_first", "first_message"),),
        prompt_background=(
            _cadence_runtime("background_every", "every_turn"),
            _cadence_runtime("background_first", "first_message"),
        ),
        response_blocking=(_cadence_runtime("response_every", "every_turn"),),
        response_background=(_cadence_runtime("response_first", "first_message"),),
    )


def _patch_plan_resolution(monkeypatch, resolver) -> None:
    monkeypatch.setattr(guardrail_execution, "resolve_guardrail_execution_plan", resolver)
    monkeypatch.setattr(prompt_guardrails, "_schedule_prompt_guardrails", Mock())


async def _prepare(**overrides):
    kwargs = {
        "tenant": "contoso",
        "user_id": "auth0|user",
        "agent_id": "agent_db_1",
        "conversation_id": "conv_1",
        "message_id": "user_1",
        "root_call_id": "call_1",
        "run_id": "run_1",
        "user_text": "hello",
        "target_user_seq": 0,
        "target_assistant_seq": 1,
        "eval_guardrails_enabled": True,
    }
    kwargs.update(overrides)
    return await prompt_guardrails.prepare_prompt_guardrails(**kwargs)


@pytest.mark.asyncio
async def test_every_message_plan_does_not_count_prior_messages(monkeypatch) -> None:
    from framework.guardrails.execution import GuardrailExecutionPlan

    expected = GuardrailExecutionPlan(prompt_background=(_cadence_runtime("every_message", "every_turn"),))
    target_number = AsyncMock()
    _patch_plan_resolution(monkeypatch, AsyncMock(return_value=expected))
    monkeypatch.setattr(prompt_guardrails, "_target_user_message_number", target_number)

    assert await _prepare() == expected
    target_number.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ordinal", "expected"), [(1, {"first_two"}), (2, {"first_two", "every_second"}), (3, set()), (4, {"every_second"})]
)
async def test_cadence_uses_the_persisted_user_message_ordinal(monkeypatch, ordinal, expected) -> None:
    from dataclasses import replace

    plan = GuardrailExecutionPlan(
        prompt_background=(
            replace(_cadence_runtime("first_two", "first_message"), cadence_count=2),
            replace(_cadence_runtime("every_second", "every_turn"), cadence_count=2),
        )
    )
    _patch_plan_resolution(monkeypatch, AsyncMock(return_value=plan))
    monkeypatch.setattr(prompt_guardrails, "_target_user_message_number", AsyncMock(return_value=ordinal))

    assert {item.slug for item in (await _prepare()).prompt_background} == expected


@pytest.mark.asyncio
async def test_later_turns_filter_the_first_message_guardrails_back_out(monkeypatch) -> None:
    """The agent-wide plan is only safe if the non-first-message turn narrows it."""

    async def _resolve(_agent_id):
        return _mixed_cadence_plan()

    _patch_plan_resolution(monkeypatch, _resolve)
    monkeypatch.setattr(prompt_guardrails, "_target_user_message_number", AsyncMock(return_value=2))

    plan = await _prepare()

    assert plan.prompt_blocking == ()
    assert {item.slug for item in plan.prompt_background} == {"background_every"}
    assert {item.slug for item in plan.response_blocking} == {"response_every"}
    assert plan.response_background == ()


@pytest.mark.asyncio
async def test_unpersisted_guardrail_target_still_raises(monkeypatch) -> None:
    """A ``None`` first-message answer stays fatal even though the plan resolved."""

    async def _resolve(_agent_id):
        return _mixed_cadence_plan()

    _patch_plan_resolution(monkeypatch, _resolve)
    monkeypatch.setattr(prompt_guardrails, "_target_user_message_number", AsyncMock(return_value=None))

    with pytest.raises(RuntimeError, match="is not the persisted user message"):
        await _prepare()


@pytest.mark.asyncio
async def test_guardrail_list_failure_propagates(monkeypatch) -> None:
    """The gather must not swallow either side's failure."""

    async def _resolve(_agent_id):
        raise ValueError("assignment read failed")

    _patch_plan_resolution(monkeypatch, _resolve)
    monkeypatch.setattr(prompt_guardrails, "_target_user_message_number", AsyncMock(return_value=1))

    with pytest.raises(ValueError, match="assignment read failed"):
        await _prepare()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", GPT_OSS_SAFEGUARD_MODEL], ids=["structured", "policy-native"])
async def test_adherence_reads_follow_up_context_without_sending_it_to_pii(monkeypatch, model) -> None:
    settings = {
        ADHERENCE_GUARDRAIL_ID: GuardrailRuntimeSettings(policy="Customer analysis only.", model=model),
        PII_GUARDRAIL_ID: GuardrailRuntimeSettings(policy="Assess current content for secrets.", model=model),
    }
    seen = {}

    async def call_guardrail_model(**kwargs):
        messages = kwargs["messages"]
        seen["adherence" if "Customer analysis only." in messages[0]["content"] else "pii"] = messages[-1]["content"]
        return _model_response('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}')

    monkeypatch.setattr(prompt_guardrails, "_require_available_guardrail_models", AsyncMock(return_value=settings))
    monkeypatch.setattr(prompt_guardrails, "_call_guardrail_model", call_guardrail_model)
    dialogue = (
        {"role": "user", "content": "Can you analyze my top customers?"},
        {"role": "assistant", "content": "Would you like them sorted by revenue?"},
    )
    await prompt_guardrails.evaluate_guardrail_policies(
        user_text="Yes",
        guardrail_settings=settings,
        tenant="contoso",
        conversation_id="conv_1",
        root_call_id="call_1",
        model_policy=None,
        content_stage="prompt",
        request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        conversation_context=dialogue,
    )

    assert json.loads(seen["adherence"].split("\n", 1)[-1]) == {"prior_dialogue": list(dialogue), "target": "Yes"}
    assert (seen["pii"] if model == GPT_OSS_SAFEGUARD_MODEL else json.loads(seen["pii"].split("\n", 1)[-1])) == "Yes"
