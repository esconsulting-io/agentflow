"""LLM guardrail evaluation: one verdict for a set of policies, shared by the prompt and response stages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.guardrails.constants import (
    GUARDRAIL_BLOCK_STATE,
    GUARDRAIL_CAUTION_STATE,
    GUARDRAIL_CLEAR_STATE,
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_MODELS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
    GUARDRAIL_STATES,
)
from agentflow_core.guardrails.definition import is_custom_guardrail_slug
from agentflow_core.guardrails.parsing import (
    build_guardrail_verdict_response_format,
    build_policy_native_messages,
    build_structured_guardrail_messages,
    extract_json_object,
)
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import (
    REASONING_BUDGET_TOKENS,
    background_reasoning_for_model,
    cheapest_supported_reasoning,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy, TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import get_available_guardrail_model_ids
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.service_registry import ServiceRegistry

if TYPE_CHECKING:
    from agentflow_core.guardrails.execution import GuardrailRuntime

logger = get_logger()

_POLICY_NATIVE_PARSE_ATTEMPTS = 2
_VERDICT_KEYS = frozenset({"state", "label", "evidence", "triggered_guardrail_ids"})
STRUCTURED_GUARDRAIL_MAX_TOKENS = 1024


@dataclass(frozen=True, slots=True)
class GuardrailVerdict:
    state: int
    label: str
    evidence: str | None
    triggered_guardrail_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GuardrailModelResponse:
    content: object
    finish_reason: str | None


class PolicyNativeGuardrailVerdictError(ValueError):
    """A policy-native model failed to produce a trustworthy verdict."""


def _llm_policy_and_model(guardrail: GuardrailRuntime) -> tuple[str, str]:
    """The policy and model a runtime guardrail is required to carry."""
    if guardrail.policy is None or guardrail.model is None:
        raise ValueError(f"Guardrail {guardrail.slug!r} has no policy or model")
    return guardrail.policy, guardrail.model


def _group_guardrails_by_model(
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    context_rule_ids: set[str],
) -> dict[tuple[str, bool, str], dict[str, str]]:
    """Policies (slug → policy) evaluated in one model call, keyed by model, context use and isolation."""
    grouped: dict[tuple[str, bool, str], dict[str, str]] = {}
    for guardrail in guardrails:
        policy, model = _llm_policy_and_model(guardrail)
        isolated_rule = (
            guardrail.slug
            if model in GUARDRAIL_POLICY_NATIVE_MODELS or is_custom_guardrail_slug(guardrail.slug)
            else ""
        )
        grouped.setdefault((model, guardrail.slug in context_rule_ids, isolated_rule), {})[guardrail.slug] = policy
    return grouped


async def _require_available_guardrail_models(
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    tenant: str,
    model_policy: TenantModelPolicy | None,
) -> None:
    """Raise unless every configured model is available under one tenant policy snapshot."""
    policy = model_policy if model_policy is not None else await get_tenant_llm_service().get_model_policy(tenant)
    available_models = get_available_guardrail_model_ids(policy)
    for guardrail in guardrails:
        _, configured_model = _llm_policy_and_model(guardrail)
        if configured_model not in available_models:
            raise TenantModelPolicyError(
                f"Guardrail model '{configured_model}' is not available for tenant '{tenant}'."
            )


async def evaluate_guardrail_policies(
    *,
    user_text: str,
    guardrails: tuple[GuardrailRuntime, ...],
    tenant: str,
    conversation_id: str,
    root_call_id: str,
    model_policy: TenantModelPolicy | None,
    content_stage: Literal["prompt", "response"],
    request_timeout: int,
    conversation_context: tuple[dict[str, str], ...],
) -> GuardrailVerdict:
    """One verdict for every LLM guardrail in ``guardrails``.

    Guardrails sharing a model and context use are evaluated in one call; policy-native and tenant-authored
    guardrails each get their own call. A failed call is not re-run on another model: it raises, unless another
    call already blocked, and the caller records it as failed open (background) or failed closed (blocking).
    """
    await _require_available_guardrail_models(guardrails, tenant=tenant, model_policy=model_policy)
    usage_context = LLMUsageContext(
        agent_name=SYSTEM_USAGE_AGENT_NAME,
        conversation_id=conversation_id,
        call_id=root_call_id,
        root_call_id=root_call_id,
    )

    async def evaluate_model_group(model: str, policies: dict[str, str], with_context: bool) -> GuardrailVerdict:
        dialogue = conversation_context if with_context else ()
        if model in GUARDRAIL_POLICY_NATIVE_MODELS:
            return await _evaluate_policy_native_guardrail(
                user_text=user_text,
                policies=policies,
                model=model,
                tenant=tenant,
                usage_context=usage_context,
                request_timeout=request_timeout,
                conversation_context=dialogue,
            )
        return await _evaluate_structured_guardrails(
            user_text=user_text,
            policies=policies,
            model=model,
            tenant=tenant,
            usage_context=usage_context,
            content_stage=content_stage,
            request_timeout=request_timeout,
            conversation_context=dialogue,
        )

    context_rule_ids = (
        {
            guardrail.slug
            for guardrail in guardrails
            if content_stage == "response" or guardrail.uses_conversation_context
        }
        if conversation_context
        else set()
    )
    grouped = _group_guardrails_by_model(guardrails, context_rule_ids=context_rule_ids)
    group_results = await bounded_gather(
        *(
            evaluate_model_group(model, policies, with_context)
            for (model, with_context, _), policies in grouped.items()
        ),
        return_exceptions=True,
    )
    verdicts: list[GuardrailVerdict] = []
    group_failure: Exception | None = None
    for result in group_results:
        if isinstance(result, Exception):
            if group_failure is None:
                group_failure = result
            continue
        if isinstance(result, BaseException):
            raise result
        verdicts.append(result)
    merged = _merge_verdicts(verdicts)
    if group_failure is not None and merged.state != GUARDRAIL_BLOCK_STATE:
        raise group_failure
    return merged


def _merge_verdicts(verdicts: list[GuardrailVerdict]) -> GuardrailVerdict:
    if not verdicts:
        return _clear_verdict()
    block_verdicts = [verdict for verdict in verdicts if verdict.state == GUARDRAIL_BLOCK_STATE]
    if block_verdicts:
        triggered: list[str] = []
        for verdict in block_verdicts:
            for guardrail_id in verdict.triggered_guardrail_ids:
                if guardrail_id not in triggered:
                    triggered.append(guardrail_id)
        primary = block_verdicts[0]
        return GuardrailVerdict(
            state=GUARDRAIL_BLOCK_STATE,
            label=primary.label,
            evidence=primary.evidence,
            triggered_guardrail_ids=tuple(triggered),
        )
    caution_verdicts = [verdict for verdict in verdicts if verdict.state == GUARDRAIL_CAUTION_STATE]
    if caution_verdicts:
        primary = caution_verdicts[0]
        return GuardrailVerdict(
            state=GUARDRAIL_CAUTION_STATE,
            label=primary.label,
            evidence=primary.evidence,
            triggered_guardrail_ids=primary.triggered_guardrail_ids,
        )
    return _clear_verdict()


def _clear_verdict() -> GuardrailVerdict:
    return GuardrailVerdict(state=GUARDRAIL_CLEAR_STATE, label="", evidence=None, triggered_guardrail_ids=())


async def _evaluate_structured_guardrails(
    *,
    user_text: str,
    policies: dict[str, str],
    model: str,
    tenant: str,
    usage_context: LLMUsageContext,
    content_stage: Literal["prompt", "response"],
    request_timeout: int,
    conversation_context: tuple[dict[str, str], ...],
) -> GuardrailVerdict:
    response = await call_guardrail_model(
        messages=build_structured_guardrail_messages(
            policies=policies,
            content_stage=content_stage,
            user_text=user_text,
            conversation_context=conversation_context,
        ),
        model=model,
        temperature=None,
        max_tokens=STRUCTURED_GUARDRAIL_MAX_TOKENS,
        response_format=build_guardrail_verdict_response_format(),
        tenant=tenant,
        usage_context=usage_context,
        request_timeout=request_timeout,
    )
    return parse_guardrail_verdict(response.content, tuple(policies))


async def _evaluate_policy_native_guardrail(
    *,
    user_text: str,
    policies: dict[str, str],
    model: str,
    tenant: str,
    usage_context: LLMUsageContext,
    request_timeout: int,
    conversation_context: tuple[dict[str, str], ...],
) -> GuardrailVerdict:
    if len(policies) != 1:
        raise ValueError("Policy-native guardrail models support exactly one guardrail per evaluation call")
    ((guardrail_id, policy),) = policies.items()
    conversation_id = usage_context.conversation_id
    root_call_id = usage_context.root_call_id
    messages = build_policy_native_messages(
        guardrail_id=guardrail_id,
        policy=policy,
        user_text=user_text,
        conversation_context=conversation_context,
    )
    response_format = build_guardrail_verdict_response_format()
    last_failure_reason = "invalid_verdict"
    for attempt in range(1, _POLICY_NATIVE_PARSE_ATTEMPTS + 1):
        response = await call_guardrail_model(
            messages=messages,
            model=model,
            temperature=GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
            max_tokens=GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
            response_format=response_format,
            tenant=tenant,
            usage_context=usage_context,
            request_timeout=request_timeout,
        )
        try:
            return parse_guardrail_verdict(response.content, (guardrail_id,))
        except ValueError:
            last_failure_reason = _policy_native_parse_failure_reason(response)
            if attempt == _POLICY_NATIVE_PARSE_ATTEMPTS:
                break
            safe_increment(
                "prompt_guardrails.policy_native.parse_retry",
                tags=[f"reason:{last_failure_reason}"],
            )
            logger.warning(
                "Policy-native guardrail verdict was invalid; retrying once for "
                f"conversation_id={conversation_id} guardrail_id={guardrail_id}",
                event="prompt_guardrails.policy_native.parse_retry",
                data={
                    "conversation_id": conversation_id,
                    "root_call_id": root_call_id,
                    "guardrail_id": guardrail_id,
                    "attempt": attempt,
                    "reason": last_failure_reason,
                    "finish_reason": response.finish_reason,
                    "content_type": type(response.content).__name__,
                    "content_length": len(response.content) if isinstance(response.content, str) else None,
                },
            )

    safe_increment(
        "prompt_guardrails.policy_native.parse_failed",
        tags=[f"reason:{last_failure_reason}"],
    )
    logger.error(
        "Policy-native guardrail verdict remained invalid after bounded retry for "
        f"conversation_id={conversation_id} guardrail_id={guardrail_id}",
        event="prompt_guardrails.policy_native.parse_failed",
        data={
            "conversation_id": conversation_id,
            "root_call_id": root_call_id,
            "guardrail_id": guardrail_id,
            "attempts": _POLICY_NATIVE_PARSE_ATTEMPTS,
            "reason": last_failure_reason,
            "finish_reason": response.finish_reason,
            "content_type": type(response.content).__name__,
            "content_length": len(response.content) if isinstance(response.content, str) else None,
        },
    )
    raise PolicyNativeGuardrailVerdictError(
        f"Policy-native guardrail returned an invalid verdict after {_POLICY_NATIVE_PARSE_ATTEMPTS} attempts "
        f"(reason={last_failure_reason})"
    )


def _policy_native_parse_failure_reason(response: GuardrailModelResponse) -> str:
    if response.finish_reason == "length":
        return "output_truncated"
    if response.content is None:
        return "empty_content"
    if not isinstance(response.content, str):
        return "invalid_content_type"
    return "invalid_verdict"


async def call_guardrail_model(
    *,
    messages: list[dict[str, str]],
    model: str,
    temperature: float | None,
    max_tokens: int,
    response_format: dict[str, Any],
    tenant: str,
    usage_context: LLMUsageContext,
    request_timeout: int,
) -> GuardrailModelResponse:
    """Send one guardrail request to exactly ``model``; the runtime evaluator and the settings probe share it."""
    if model in GUARDRAIL_POLICY_NATIVE_MODELS:
        reasoning = background_reasoning_for_model(model)
    else:
        # With reasoning off, structured checks can miss forbidden literals embedded in longer words.
        spec = get_model_spec(model)
        reasoning = cheapest_supported_reasoning(spec, prefer_effort=True)
        if spec is not None and spec.thinking_mechanism == "budget" and reasoning.effort is not None:
            # Budgeted thinking counts against max_tokens. Leave room for the verdict itself.
            max_tokens += REASONING_BUDGET_TOKENS[reasoning.effort]

    llm_service = ServiceRegistry.get("llm_service")
    result = await llm_service.create_chat_completion(
        messages=messages,
        model=model,
        temperature=temperature,
        stream=False,
        reasoning=reasoning,
        max_tokens=max_tokens,
        tenant_id=tenant,
        allow_model_policy_fallback=False,
        request_timeout=request_timeout,
        context=usage_context,
        response_format=response_format,
    )
    if not result.choices:
        return GuardrailModelResponse(content=None, finish_reason=None)
    choice = result.choices[0]
    return GuardrailModelResponse(
        content=choice.message.content,
        finish_reason=choice.finish_reason if isinstance(choice.finish_reason, str) else None,
    )


def parse_guardrail_verdict(content: object, active_ids: tuple[str, ...]) -> GuardrailVerdict:
    """Parse one exact verdict object whose triggered ids are a duplicate-free subset of ``active_ids``."""
    payload = extract_json_object(content)
    if payload is None:
        raise ValueError("LLM returned empty or non-JSON guardrail verdict")

    if set(payload) != _VERDICT_KEYS:
        raise ValueError("Guardrail verdict has missing or unexpected fields")

    state = payload["state"]
    if isinstance(state, bool) or state not in GUARDRAIL_STATES:
        raise ValueError("Guardrail verdict state must be -1, 0, or 1")

    label = payload["label"]
    evidence = payload["evidence"]
    triggered = payload["triggered_guardrail_ids"]
    if not isinstance(label, str):
        raise ValueError("Guardrail verdict label must be a string")
    if evidence is not None and not isinstance(evidence, str):
        raise ValueError("Guardrail verdict evidence must be a string when present")
    if not isinstance(triggered, list):
        raise ValueError("Guardrail verdict has invalid triggered_guardrail_ids type")

    triggered_ids: list[str] = []
    for item in triggered:
        if not isinstance(item, str) or item not in active_ids:
            raise ValueError("Guardrail verdict includes an inactive guardrail id")
        if item in triggered_ids:
            raise ValueError("Guardrail verdict includes duplicate guardrail ids")
        triggered_ids.append(item)

    cleaned_label = redact_text(label.strip(), max_chars=128)
    cleaned_evidence = (
        redact_text(evidence.strip(), max_chars=512) if evidence is not None and evidence.strip() else None
    )

    if state == GUARDRAIL_CLEAR_STATE:
        if cleaned_label:
            raise ValueError("Clear guardrail verdict cannot include a label")
        if triggered_ids:
            raise ValueError("Clear guardrail verdict cannot include triggered_guardrail_ids")
    else:
        if not triggered_ids:
            raise ValueError("Non-clear guardrail verdict requires triggered_guardrail_ids")
        if not cleaned_label and cleaned_evidence is None:
            raise ValueError("Non-clear guardrail verdict requires label or evidence")

    return GuardrailVerdict(
        state=state,
        label=cleaned_label,
        evidence=cleaned_evidence,
        triggered_guardrail_ids=tuple(triggered_ids),
    )
