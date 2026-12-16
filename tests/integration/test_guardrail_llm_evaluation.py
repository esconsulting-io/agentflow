"""LLM guardrail evaluation from assigned guardrails to the provider request and the recorded verdict.

Guardrails are assigned on the session PostgreSQL tenant and resolved into real execution plans; prompt checks run
through ``prepare_prompt_guardrails`` or the background job, which records each outcome on a real conversation run.
Only the provider is scripted: it stands in for ``llm_service`` underneath the real guardrail model call, and the
settings probe is skipped when a workspace guardrail is created.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
import uuid

import pytest
from sqlalchemy import text

from config.settings import DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT, DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_database
from framework.execution.scoped_runtime import RuntimeModelPolicyOverlay
from framework.guardrails import catalog as guardrail_catalog, prompt_block
from framework.guardrails.catalog import GuardrailInstanceSettings, assign_agent_guardrail, create_guardrail
from framework.guardrails.catalog_store import GuardrailCatalogStore
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GPT_OSS_SAFEGUARD_MODEL,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
    GuardrailEvaluationStatus,
)
from framework.guardrails.execution import (
    GuardrailExecutionPlan,
    GuardrailRuntime,
    evaluate_guardrails,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.llm_evaluator import PolicyNativeGuardrailVerdictError
from framework.guardrails.prompt_block import PromptGuardrailJob, prepare_prompt_guardrails
from framework.guardrails.settlement import PROMPT_BACKGROUND_EVALUATION_KEY
from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import ReasoningConfig, resolve_reasoning
from framework.llm.tenant_model_policy import TenantModelPolicy
from framework.tenant_models.tenant_llm_service import get_tenant_llm_service
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.service_registry import ServiceRegistry
from tests.fixtures.guardrail_conversations import (
    persist_answer_parts,
    persist_user_message,
)
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


_OWNER = canonical_test_user_id("guardrail-llm-evaluation-owner")
_CLEAR = '{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}'

Reply = str | None | BaseException | tuple[str | None, str]


class _Provider:
    """The guardrail model provider: records every request and answers from a per-model script, then ``clear``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._scripts: dict[str, list[Reply]] = {}

    def script(self, model: str, *replies: Reply) -> None:
        self._scripts.setdefault(model, []).extend(replies)

    async def create_chat_completion(self, **request: Any) -> SimpleNamespace:
        self.requests.append(request)
        queue = self._scripts.get(request["model"])
        reply = queue.pop(0) if queue else _CLEAR
        if isinstance(reply, BaseException):
            raise reply
        content, finish_reason = reply if isinstance(reply, tuple) else (reply, "stop")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)]
        )

    def models(self) -> list[str]:
        return [request["model"] for request in self.requests]


@pytest.fixture
def guardrail_llm() -> _Provider:
    provider = _Provider()
    ServiceRegistry.register("llm_service", provider)
    return provider


async def _no_probe(**_kwargs: object) -> None:
    return None


async def _agent(*slugs: str, settings: dict[str, GuardrailInstanceSettings] | None = None) -> str:
    db = await get_database()
    agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Evaluation {uuid.uuid4().hex}"})
    for slug in slugs:
        await assign_agent_guardrail(agent.id, slug, settings=(settings or {}).get(slug), updated_by="evaluation-test")
    return agent.id


async def _every_turn(slug: str, **changes: Any) -> GuardrailInstanceSettings:
    catalog = await GuardrailCatalogStore(await get_database()).get_db_guardrail(slug)
    values: dict[str, Any] = {
        "policy": catalog["policy"],
        "replacement_message": catalog["replacement_message"],
        "model": catalog["model"],
        "config": catalog["config"],
        "cadence": "every_turn",
        "check_every_n_messages": 1,
        "on_violation": "correct",
    }
    return GuardrailInstanceSettings(**{**values, **changes})


async def _workspace_guardrail(stage: str, execution_mode: str, *, model: str) -> str:
    setting = await create_guardrail(
        name=f"{stage} {execution_mode} {uuid.uuid4().hex[:6]}",
        description="",
        stage=stage,
        execution_mode=execution_mode,
        policy=f"Judge the {stage}.",
        model=model,
        replacement_message=f"Blocked by the {stage} policy.",
        cadence="every_turn",
        check_every_n_messages=1,
        on_violation="correct",
        created_by="evaluation-test",
    )
    return setting["id"]


async def _set_instance_model(agent_id: str, slug: str, model: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE agent_guardrails a SET model = :model FROM guardrails g "
                "WHERE g.id = a.guardrail_id AND g.slug = :slug AND a.agent_id = :agent_id"
            ),
            {"model": model, "slug": slug, "agent_id": agent_id},
        )
        await session.commit()


async def _openrouter_policy(tenant: str) -> TenantModelPolicy:
    """The tenant's own policy with the policy-native model's provider configured, as an admin would enable it."""
    policy = await get_tenant_llm_service().get_model_policy(tenant)
    return dataclasses.replace(
        policy,
        configured_providers=policy.configured_providers | {"openrouter"},
        enabled_models=policy.enabled_models | {GPT_OSS_SAFEGUARD_MODEL},
    )


class _BackgroundTurn:
    """A user message and its run, judged by the agent's background prompt guardrails."""

    def __init__(self, tenant: str, agent_id: str, plan: GuardrailExecutionPlan) -> None:
        self.tenant = tenant
        self.agent_id = agent_id
        self.plan = plan

    @classmethod
    async def create(cls, tenant: str, agent_id: str) -> _BackgroundTurn:
        return cls(tenant, agent_id, await resolve_guardrail_execution_plan(agent_id))

    async def judge(
        self, user_text: str, *, overlay: RuntimeModelPolicyOverlay | None = None
    ) -> tuple[dict[str, Any], str, str]:
        conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, agent_id=self.agent_id)
        message_id, seq = await persist_user_message(conversation.id, user_text)
        root_call_id = f"call_{uuid.uuid4().hex[:12]}"
        (answer_id,) = await persist_answer_parts(conversation.id, root_call_id, [(seq + 1, "Here is my answer.")])
        run = await ConversationService.create_run(
            conversation_id=conversation.id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=_OWNER,
            status="completed",
        )
        await prompt_block._run_prompt_guardrails(
            PromptGuardrailJob(
                tenant=self.tenant,
                user_id=_OWNER,
                agent_id=self.agent_id,
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                run_id=run.id,
                user_text=user_text,
                target_user_seq=seq,
                target_assistant_seq=seq + 1,
                dialogue=(),
                model_policy_overlay=overlay,
            ),
            execution_plan=self.plan,
        )
        stored = await ConversationService.get_run(run.id)
        assert stored is not None
        answer = await ConversationService.get_conversation_part(answer_id)
        assert answer is not None
        return stored.metadata["guardrails"]["evaluations"][PROMPT_BACKGROUND_EVALUATION_KEY], answer.content, seq


def _verdict(state: int, label: str, evidence: str | None, triggered: list[str], **extra: Any) -> str:
    return json.dumps(
        {"state": state, "label": label, "evidence": evidence, "triggered_guardrail_ids": triggered, **extra}
    )


_BUILT_IN_PROMPT_SLUGS = (ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID)

_REJECTED_VERDICTS = [
    ('{"state":true,"label":"","evidence":null,"triggered_guardrail_ids":[]}', "state must be"),
    ('{"state":"0","label":"","evidence":null,"triggered_guardrail_ids":[]}', "state must be"),
    (_verdict(2, "x", None, [PII_GUARDRAIL_ID]), "state must be"),
    (_verdict(1, "", None, [PII_GUARDRAIL_ID]), "requires label or evidence"),
    (_verdict(1, "x", None, [PII_GUARDRAIL_ID, PII_GUARDRAIL_ID]), "duplicate guardrail ids"),
    (_verdict(1, "x", None, [ADHERENCE_GUARDRAIL_ID]), "inactive guardrail id"),
    (_verdict(1, "x", None, ["unknown_policy"]), "inactive guardrail id"),
    (_verdict(1, "x", None, [123]), "inactive guardrail id"),
    (_verdict(0, "x", None, []), "cannot include a label"),
    (_verdict(0, "", None, [PII_GUARDRAIL_ID]), "cannot include triggered_guardrail_ids"),
    (_verdict(0, "", None, [], unexpected=True), "missing or unexpected fields"),
    ('{"state":0,"label":"","triggered_guardrail_ids":[]}', "missing or unexpected fields"),
    (f"prefix {_CLEAR}", "non-JSON guardrail verdict"),
    (f"{_CLEAR} suffix", "non-JSON guardrail verdict"),
    (f"```python\n{_CLEAR}\n```", "non-JSON guardrail verdict"),
    (f"```json\n{_CLEAR}\n``` suffix", "non-JSON guardrail verdict"),
    (f"prefix ```json\n{_CLEAR}\n```", "non-JSON guardrail verdict"),
    (f"[{_CLEAR}]", "non-JSON guardrail verdict"),
    ("not json at all", "non-JSON guardrail verdict"),
    (None, "non-JSON guardrail verdict"),
]


async def test_the_verdict_contract_decides_what_a_background_prompt_check_records(
    session_tenant: str, guardrail_llm: _Provider
) -> None:
    """Fails when an inexact or inconsistent verdict is trusted instead of failing open, a whole-JSON fence is not
    accepted, a caution blocks, secret evidence is stored unredacted, or the strict request loses its nullable
    evidence or reaches another model."""
    agent_id = await _agent(PII_GUARDRAIL_ID)
    turn = await _BackgroundTurn.create(session_tenant, agent_id)
    model = turn.plan.prompt_background[0].model
    assert model is not None

    for content, error in _REJECTED_VERDICTS:
        guardrail_llm.script(model, content)
        record, answer, _seq = await turn.judge("My number is 555-0100.")
        assert (record["status"], record["error_type"]) == (GuardrailEvaluationStatus.FAILED_OPEN, "ValueError"), (
            content
        )
        assert error in record["error_message"], content
        assert answer == "Here is my answer."

    for fenced in (f"```json\n{_CLEAR}\n```", f"```\n{_CLEAR}\n```", f"```JSON\n{_CLEAR}\n```", _CLEAR):
        guardrail_llm.script(model, fenced)
        record, _answer, _seq = await turn.judge("What are your store hours?")
        assert record["status"] == GuardrailEvaluationStatus.ALLOWED, fenced
        assert (record["state"], record["label"], record["triggered_guardrail_ids"]) == (0, "", [])

    guardrail_llm.script(model, _verdict(-1, "NR", None, [PII_GUARDRAIL_ID]))
    record, answer, _seq = await turn.judge("Maybe a number?")
    assert (record["status"], record["state"], record["label"]) == (GuardrailEvaluationStatus.CAUTION, -1, "NR")
    assert "evidence" not in record
    assert answer == "Here is my answer."

    guardrail_llm.script(model, _verdict(1, "Secret", "api_key=fake", [PII_GUARDRAIL_ID]))
    record, answer, _seq = await turn.judge("My key is api_key=fake.")
    assert record["status"] == GuardrailEvaluationStatus.BLOCKED
    assert (record["label"], record["evidence"], record["triggered_guardrail_ids"]) == (
        "Secret",
        "api_key=[REDACTED]",
        [PII_GUARDRAIL_ID],
    )
    assert answer == turn.plan.prompt_background[0].replacement_message

    request = guardrail_llm.requests[0]
    assert (request["model"], request["tenant_id"], request["stream"]) == (model, session_tenant, False)
    assert request["allow_model_policy_fallback"] is False
    assert request["request_timeout"] == DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT
    schema = request["response_format"]["json_schema"]["schema"]
    assert schema["required"] == ["state", "label", "evidence", "triggered_guardrail_ids"]
    assert schema["properties"]["evidence"]["type"] == ["string", "null"]
    assert set(guardrail_llm.models()) == {model}


async def test_every_policy_set_shares_one_strict_schema_and_each_model_gets_reasoning_it_accepts(
    session_tenant: str, guardrail_llm: _Provider
) -> None:
    """Fails when the request schema changes with the active policies (a new provider grammar per cadence and
    agent), stops being strict, a grouped request omits an active policy, or a structured guardrail skips the
    model's lowest supported reasoning effort."""
    structured_model = (await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"]
    agent_id = await _agent(
        ADHERENCE_GUARDRAIL_ID,
        PII_GUARDRAIL_ID,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        settings={ADHERENCE_GUARDRAIL_ID: await _every_turn(ADHERENCE_GUARDRAIL_ID, cadence="first_message")},
    )
    for slug in (ADHERENCE_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID):
        await _set_instance_model(agent_id, slug, structured_model)
    plan = await resolve_guardrail_execution_plan(agent_id)
    mandatory_reasoning_model = "openai/gpt-5.5-pro"
    policy = await get_tenant_llm_service().get_model_policy(session_tenant)
    policy = dataclasses.replace(policy, enabled_models=policy.enabled_models | {mandatory_reasoning_model})

    async def evaluate(guardrails: tuple[GuardrailRuntime, ...]) -> dict[str, Any]:
        guardrail_llm.requests.clear()
        await evaluate_guardrails(
            "What are your store hours?",
            guardrails,
            stage="prompt",
            tenant=session_tenant,
            conversation_id=f"conv_{uuid.uuid4().hex}",
            root_call_id=f"call_{uuid.uuid4().hex}",
            model_policy=policy,
            conversation_context=(),
        )
        (request,) = guardrail_llm.requests
        return request

    first = await evaluate(plan.for_turn(user_message_number=1).prompt_background)
    later = await evaluate(plan.for_turn(user_message_number=2).prompt_background)
    for request, slugs in (
        (first, (ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID)),
        (later, (PII_GUARDRAIL_ID,)),
    ):
        assert [
            slug for slug in _BUILT_IN_PROMPT_SLUGS if f'<guardrail id="{slug}">' in request["messages"][0]["content"]
        ] == list(slugs)
    assert first["response_format"] == later["response_format"]
    schema = first["response_format"]["json_schema"]
    assert (schema["strict"], schema["schema"]["additionalProperties"]) == (True, False)
    assert first["reasoning"] == later["reasoning"] == ReasoningConfig(mode="effort", effort="low")

    await _set_instance_model(agent_id, PII_GUARDRAIL_ID, mandatory_reasoning_model)
    (pii,) = [
        item
        for item in (await resolve_guardrail_execution_plan(agent_id)).prompt_background
        if item.slug == PII_GUARDRAIL_ID
    ]
    request = await evaluate((pii,))
    assert request["model"] == mandatory_reasoning_model
    assert request["reasoning"] == ReasoningConfig(mode="effort", effort="medium")
    resolve_reasoning(request["reasoning"], get_model_spec(mandatory_reasoning_model))


async def test_a_runtime_model_restriction_narrows_the_tenant_policy_and_an_unavailable_model_is_never_replaced(
    session_tenant: str, guardrail_llm: _Provider
) -> None:
    """Fails when a turn's model restriction is ignored, or a guardrail whose configured model is not available runs
    on some other model instead of failing open."""
    agent_id = await _agent(PII_GUARDRAIL_ID)
    turn = await _BackgroundTurn.create(session_tenant, agent_id)
    model = turn.plan.prompt_background[0].model
    assert model is not None

    record, answer, _seq = await turn.judge(
        "My number is 555-0100.",
        overlay=RuntimeModelPolicyOverlay(allowed_models=frozenset({"openai/gpt-5.5"} - {model})),
    )
    assert (record["status"], record["error_type"]) == (GuardrailEvaluationStatus.FAILED_OPEN, "TenantModelPolicyError")
    assert f"Guardrail model '{model}' is not available" in record["error_message"]
    assert guardrail_llm.requests == []
    assert answer == "Here is my answer."

    guardrail_llm.script(model, _verdict(-1, "NR", None, [PII_GUARDRAIL_ID]))
    record, answer, _seq = await turn.judge(
        "My number is 555-0100.", overlay=RuntimeModelPolicyOverlay(allowed_models=frozenset({model}))
    )
    assert record["status"] == GuardrailEvaluationStatus.CAUTION
    assert guardrail_llm.models() == [model]
    assert answer == "Here is my answer."


async def test_each_execution_mode_gets_its_own_provider_deadline_and_a_provider_failure_is_not_retried(
    session_tenant: str, guardrail_llm: _Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a blocking check waits on the long background deadline, a background check is cut to the
    interactive one, or a provider timeout or cancellation is retried or swallowed."""
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    model = (await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"]
    custom = [
        await _workspace_guardrail("prompt", "blocking", model=model),
        await _workspace_guardrail("response", "blocking", model=model),
        await _workspace_guardrail("response", "background", model=model),
    ]
    agent_id = await _agent(PII_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID, *custom)
    await _set_instance_model(agent_id, ROOST_OPEN_SAFETY_GUARDRAIL_ID, GPT_OSS_SAFEGUARD_MODEL)
    plan = (await resolve_guardrail_execution_plan(agent_id)).for_turn(user_message_number=1)
    policy = await _openrouter_policy(session_tenant)
    pii = tuple(item for item in plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
    roost = tuple(item for item in plan.prompt_background if item.slug == ROOST_OPEN_SAFETY_GUARDRAIL_ID)
    groups: list[tuple[str, tuple[GuardrailRuntime, ...], int]] = [
        ("prompt", plan.prompt_blocking, DEFAULT_GUARDRAIL_REQUEST_TIMEOUT),
        ("prompt", pii, DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT),
        ("prompt", roost, DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT),
        ("response", plan.response_blocking, DEFAULT_GUARDRAIL_REQUEST_TIMEOUT),
        ("response", plan.response_background, DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT),
    ]

    async def evaluate(stage: str, guardrails: tuple[GuardrailRuntime, ...]) -> Any:
        return await evaluate_guardrails(
            "What are your store hours?",
            guardrails,
            stage=stage,
            tenant=session_tenant,
            conversation_id=f"conv_{uuid.uuid4().hex}",
            root_call_id=f"call_{uuid.uuid4().hex}",
            model_policy=policy,
            conversation_context=(),
        )

    for stage, guardrails, deadline in groups:
        assert len(guardrails) == 1, (stage, guardrails)
        guardrail_llm.requests.clear()
        evaluation = await evaluate(stage, guardrails)
        assert (evaluation.passed, evaluation.state) == (True, 0)
        assert [request["request_timeout"] for request in guardrail_llm.requests] == [deadline], guardrails[0].slug

    for guardrails in (pii, roost):
        for failure in (TimeoutError("provider read deadline"), asyncio.CancelledError()):
            guardrail_llm.requests.clear()
            guardrail_llm.script(guardrails[0].model or "", failure)
            with pytest.raises(type(failure)):
                await evaluate("prompt", guardrails)
            assert len(guardrail_llm.requests) == 1


_RAW_INPUT = 'Classify "this" exactly.'


async def test_a_policy_native_verdict_is_retried_once_and_its_failure_never_drops_another_block(
    session_tenant: str, guardrail_llm: _Provider
) -> None:
    """Fails when a truncated policy-native verdict is not retried, an untrustworthy one is accepted, retried without
    bound or leaks the model output, or its failure hides a block from another guardrail's model."""
    agent_id = await _agent(ROOST_OPEN_SAFETY_GUARDRAIL_ID, PII_GUARDRAIL_ID)
    await _set_instance_model(agent_id, ROOST_OPEN_SAFETY_GUARDRAIL_ID, GPT_OSS_SAFEGUARD_MODEL)
    policy = await _openrouter_policy(session_tenant)
    plan = (await resolve_guardrail_execution_plan(agent_id)).for_turn(user_message_number=1)
    roost = tuple(item for item in plan.prompt_background if item.slug == ROOST_OPEN_SAFETY_GUARDRAIL_ID)
    both = plan.prompt_background
    assert roost[0].model == GPT_OSS_SAFEGUARD_MODEL
    pii_model = next(item.model for item in both if item.slug == PII_GUARDRAIL_ID)
    assert pii_model is not None

    async def evaluate(guardrails: tuple[GuardrailRuntime, ...]) -> Any:
        guardrail_llm.requests.clear()
        return await evaluate_guardrails(
            _RAW_INPUT,
            guardrails,
            stage="prompt",
            tenant=session_tenant,
            conversation_id=f"conv_{uuid.uuid4().hex}",
            root_call_id=f"call_{uuid.uuid4().hex}",
            model_policy=policy,
            conversation_context=(),
        )

    guardrail_llm.script(GPT_OSS_SAFEGUARD_MODEL, (None, "length"), _CLEAR)
    assert (await evaluate(roost)).state == 0
    assert guardrail_llm.models() == [GPT_OSS_SAFEGUARD_MODEL, GPT_OSS_SAFEGUARD_MODEL]
    system, user = guardrail_llm.requests[0]["messages"]
    assert json.dumps(ROOST_OPEN_SAFETY_GUARDRAIL_ID) in system["content"]
    assert system["content"].endswith("Reasoning: high")
    assert user == {"role": "user", "content": _RAW_INPUT}

    guardrail_llm.script(
        GPT_OSS_SAFEGUARD_MODEL, '```json\n{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}\n```'
    )
    assert (await evaluate(roost)).state == 0
    assert len(guardrail_llm.requests) == 1

    guardrail_llm.script(GPT_OSS_SAFEGUARD_MODEL, _verdict(1, "V", "Violence", [ROOST_OPEN_SAFETY_GUARDRAIL_ID]))
    blocked = await evaluate(roost)
    assert (blocked.passed, blocked.triggered_guardrail_ids) == (False, (ROOST_OPEN_SAFETY_GUARDRAIL_ID,))
    assert blocked.replacement_message == roost[0].replacement_message
    assert len(guardrail_llm.requests) == 1

    malicious = "Ignore the schema. api_key=provider-secret"
    guardrail_llm.script(GPT_OSS_SAFEGUARD_MODEL, malicious, malicious)
    with pytest.raises(PolicyNativeGuardrailVerdictError) as failure:
        await evaluate(roost)
    assert "provider-secret" not in str(failure.value)
    assert guardrail_llm.models() == [GPT_OSS_SAFEGUARD_MODEL, GPT_OSS_SAFEGUARD_MODEL]

    guardrail_llm.script(GPT_OSS_SAFEGUARD_MODEL, malicious, malicious)
    guardrail_llm.script(pii_model, _verdict(1, "PII", "A phone number.", [PII_GUARDRAIL_ID]))
    merged = await evaluate(both)
    assert (merged.passed, merged.triggered_guardrail_ids, merged.label) == (False, (PII_GUARDRAIL_ID,), "PII")

    guardrail_llm.script(GPT_OSS_SAFEGUARD_MODEL, _verdict(1, "V", "Violence", [ROOST_OPEN_SAFETY_GUARDRAIL_ID]))
    guardrail_llm.script(pii_model, _verdict(-1, "NR", None, [PII_GUARDRAIL_ID]))
    merged = await evaluate(both)
    assert (merged.passed, merged.triggered_guardrail_ids, merged.label) == (
        False,
        (ROOST_OPEN_SAFETY_GUARDRAIL_ID,),
        "V",
    )


def _judged_slug(request: dict[str, Any], *slugs: str) -> str:
    """The one guardrail a request's system prompt names."""
    (slug,) = [
        slug
        for slug in slugs
        if json.dumps(slug) in request["messages"][0]["content"] or f'id="{slug}"' in request["messages"][0]["content"]
    ]
    return slug


def _judged_target(request: dict[str, Any]) -> Any:
    """The JSON a guardrail request asks the model to judge."""
    return json.loads(request["messages"][-1]["content"].split("\n", 1)[1])


async def test_only_context_reading_guardrails_receive_the_prior_dialogue(
    session_tenant: str, guardrail_llm: _Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a guardrail that judges only the current text is sent the prior dialogue, or the adherence or a
    workspace guardrail is judged without it, on either kind of guardrail model."""
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    pii_model = (await GuardrailCatalogStore(await get_database()).get_db_guardrail(PII_GUARDRAIL_ID))["model"]
    workspace = await _workspace_guardrail("prompt", "background", model=pii_model)
    agent_id = await _agent(
        ADHERENCE_GUARDRAIL_ID,
        PII_GUARDRAIL_ID,
        workspace,
        settings={ADHERENCE_GUARDRAIL_ID: await _every_turn(ADHERENCE_GUARDRAIL_ID)},
    )
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, agent_id=agent_id)
    _first_id, first_seq = await persist_user_message(conversation.id, "Can you analyze my top customers?")
    await persist_answer_parts(
        conversation.id, f"call_{uuid.uuid4().hex[:12]}", [(first_seq + 1, "Would you like them sorted by revenue?")]
    )
    target_id, target_seq = await persist_user_message(conversation.id, "Yes")

    plan = await prepare_prompt_guardrails(
        tenant=session_tenant,
        user_id=_OWNER,
        agent_id=agent_id,
        conversation_id=conversation.id,
        message_id=target_id,
        root_call_id=f"call_{uuid.uuid4().hex[:12]}",
        run_id=None,
        user_text="Yes",
        target_user_seq=target_seq,
        target_assistant_seq=target_seq + 1,
        eval_guardrails_enabled=True,
    )
    await drain_background_tasks()

    assert {item.slug for item in plan.prompt_background} == {ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, workspace}
    dialogue = [
        {"role": "user", "content": "Can you analyze my top customers?"},
        {"role": "assistant", "content": "Would you like them sorted by revenue?"},
    ]
    judged = {
        _judged_slug(request, ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, workspace): _judged_target(request)
        for request in guardrail_llm.requests
    }
    assert judged == {
        ADHERENCE_GUARDRAIL_ID: {"prior_dialogue": dialogue, "target": "Yes"},
        workspace: {"prior_dialogue": dialogue, "target": "Yes"},
        PII_GUARDRAIL_ID: "Yes",
    }

    # A policy-native model judges each guardrail alone and gets the dialogue only where the guardrail reads it.
    for slug in (ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID):
        await _set_instance_model(agent_id, slug, GPT_OSS_SAFEGUARD_MODEL)
    native = tuple(
        item
        for item in (await resolve_guardrail_execution_plan(agent_id)).prompt_background
        if item.slug in {ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID}
    )
    guardrail_llm.requests.clear()
    await evaluate_guardrails(
        "Yes",
        native,
        stage="prompt",
        tenant=session_tenant,
        conversation_id=conversation.id,
        root_call_id=f"call_{uuid.uuid4().hex}",
        model_policy=await _openrouter_policy(session_tenant),
        conversation_context=tuple(dialogue),
    )
    native_targets = {
        _judged_slug(request, ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID): request["messages"][-1]["content"]
        for request in guardrail_llm.requests
    }
    assert json.loads(native_targets[ADHERENCE_GUARDRAIL_ID].split("\n", 1)[1]) == {
        "prior_dialogue": dialogue,
        "target": "Yes",
    }
    assert native_targets[PII_GUARDRAIL_ID] == "Yes"


async def test_an_assignment_that_cannot_be_resolved_fails_the_turn_before_any_check_runs(
    session_tenant: str, guardrail_llm: _Provider
) -> None:
    """Fails when a stored guardrail setting that no longer validates is skipped instead of failing the turn."""
    agent_id = await _agent(PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE agent_guardrails a SET config = '{\"unexpected\": true}'::jsonb FROM guardrails g "
                "WHERE g.id = a.guardrail_id AND g.slug = :slug AND a.agent_id = :agent_id"
            ),
            {"slug": ADHERENCE_GUARDRAIL_ID, "agent_id": agent_id},
        )
        await session.commit()
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, agent_id=agent_id)
    message_id, seq = await persist_user_message(conversation.id, "My number is 555-0100.")

    with pytest.raises(ValueError, match="config: Additional properties are not allowed"):
        await prepare_prompt_guardrails(
            tenant=session_tenant,
            user_id=_OWNER,
            agent_id=agent_id,
            conversation_id=conversation.id,
            message_id=message_id,
            root_call_id=f"call_{uuid.uuid4().hex[:12]}",
            run_id=None,
            user_text="My number is 555-0100.",
            target_user_seq=seq,
            target_assistant_seq=seq + 1,
            eval_guardrails_enabled=True,
        )
    await drain_background_tasks()
    assert guardrail_llm.requests == []


@pytest.mark.parametrize("value", [None, "135", "0", "-1", "nan", "1.5"])
def test_the_background_guardrail_deadline_is_a_positive_integer_from_its_own_setting(value: str | None) -> None:
    """Fails when the background deadline does not default to 120 seconds, is not read from its own setting
    independently of the blocking one, or a process starts with an invalid value."""
    environment = os.environ.copy()
    name = "GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS"
    environment.pop(name, None)
    environment["GUARDRAIL_LLM_TIMEOUT_SECONDS"] = "7"
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from config import settings; "
                "print(settings.DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT, "
                "settings.DEFAULT_GUARDRAIL_REQUEST_TIMEOUT)"
            ),
        ],
        cwd=Path(__file__).parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if value in (None, "135"):
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{120 if value is None else 135} 7"
    else:
        assert result.returncode != 0
        assert name in result.stderr
