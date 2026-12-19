"""A chat with the eval improver reads, launches and adopts through the real endpoints and approval boundary."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update

from agents.eval_improver_agent import EVAL_IMPROVER_AGENT_ID, EVAL_IMPROVER_AGENT_NAME
from agents.resource_author_agent import ResourceAuthorAgent
from app import agent_chat_execution
from app.api_errors import ApiError, api_error_handler
from app.asgi import app
from app.endpoints import (
    agents as agents_endpoint,
    artifact_types as artifact_types_endpoint,
    artifacts as artifacts_endpoint,
    evals as evals_endpoint,
    prompt_blocks as prompt_blocks_endpoint,
    skills as skills_endpoint,
    tools as tools_endpoint,
)
from app.endpoints.shared import BaseAgentRequest
from app.eval_improvement import (
    API_PREFIX,
    READ_ROUTES,
    RUN_REPORT_ROUTE,
    ApplicationEvalImprovement,
    register_eval_improvement,
)
from app.middleware.auth import get_current_principal, get_current_user
from config.agent_identity import MAIN_AGENT_NAME
from framework.agent_catalog import shared_registry
from framework.agents.configuration_service import AgentConfigurationService
from framework.batch import job_store
from framework.batch.job_store import mark_completed, mark_processing
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog.evaluation_config_integrity import capture_configuration
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import get_async_session, get_database, tenant_context
from framework.database.migration_models import (
    AgentTools,
    ArtifactInstance,
    ConversationRun,
    EvaluationRequestReceipt,
    ExecutionMetric,
    ToolModel,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.evals.datasets import EvaluationQuestionInput, QuestionTurn
from framework.evals.judge_contract import EVALUATION_JUDGE_ROLE
from framework.evals.question_set_persistence import EvaluationQuestionSetInput
from framework.evals.run_models import EvaluationModelConfig
from framework.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationRunCreateRequest
from framework.evaluation_runs.evaluation_run_service import EvaluationRunService
from framework.exceptions import ToolError
from framework.identity.principal import AuthenticatedPrincipal
from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import ReasoningConfig
from framework.models.approval_models import ApprovalStatus
from framework.prompts.prompt_config_service import get_prompt_config_service
from framework.request_capture import _redacted_canonical_bytes, _sha256
from framework.tools import executable_approval
from framework.tools.approval_manager import get_approval_manager
from framework.tools.content_trust import UNTRUSTED_WEB
from framework.tools.execution_safety import record_untrusted_content
from framework.tools.tool_service import ToolService
from framework.utils.service_registry import ServiceRegistry
from framework.workers.outbox_handlers import _record_llm_request_snapshot
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.admin_only_agent import declare_admin_only
from tests.fixtures.api_client import authenticated_client
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.provider_model_listing import install_provider_model_listing
from tests.fixtures.request_snapshot_payloads import compress_b64
from tests.fixtures.session_database import clone_migrated_tenant
from tests.fixtures.tenant_model_policy import (
    platform_model_policy,
    use_platform_provider_keys,
    use_tenant_model_policy,
)
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)
from tests.integration.conftest import _OWNED_TENANT_PREFIX, _drop_tenant_database
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]
MODEL = "openai/gpt-5.4-mini"
LOW = {"mode": "effort", "effort": "low"}
HIGH = {"mode": "effort", "effort": "high"}
REASON = "Two sums fail because answers explain themselves. This run shows whether short answers pass."
PASS_VERDICT = (
    '{"verdict":"pass","reason":"Matches the expected answer.",'
    '"turns":[{"turn":1,"verdict":"pass","reason":"Matches the expected answer."}]}'
)
FAIL_VERDICT = PASS_VERDICT.replace('"pass"', '"fail"').replace("Matches the expected answer.", "Adds an explanation.")
CONFIG = EvaluationModelConfig(model_id=MODEL, reasoning=ReasoningConfig(mode="effort", effort="low"))
LOCKED_BUDGET_SENTINEL = "424242.4242"
JUDGE_MARKER = EVALUATION_JUDGE_ROLE.splitlines()[0]
INSTRUCTIONS = {"id": "instructions", "label": "System instructions", "tokens": 10}
DEBUG_CONTEXT_USAGE = {
    "debug_capture": True,
    "primary_input_tokens": 10,
    "primary_context_window_size": 100,
    "primary_context_usage_summary": {
        "version": 1,
        "context_window_tokens": 100,
        "detail_available": True,
        "categories": [{**INSTRUCTIONS, "item_count": 1}],
    },
    "primary_context_usage_detail": {
        "version": 1,
        "model": MODEL,
        "categories": [
            {
                **INSTRUCTIONS,
                "items": [
                    {
                        "id": "instructions-1",
                        "label": "System instructions 1",
                        "source_type": "system_message",
                        "tokens": 10,
                        "content": "Answer the question.",
                        "metadata": {},
                        "render_order": 0,
                    }
                ],
            }
        ],
    },
}


class ScriptedLLM(MockLLMService):
    """The provider boundary: plays the improver's tool calls in order, answers evaluated agents with "4" and the
    judge with a pass verdict unless it judges ``failing``, has the main agent delegate its turn to the improver, and
    keeps every tool result the improver receives; once its calls are played the improver answers ``answer``."""

    def __init__(self, steps: list[tuple[str, dict]], failing: str | None = None, answer: str = "Done.") -> None:
        super().__init__()
        self.steps = list(steps)
        self.failing = failing
        self.answer = answer
        self.results: list[str] = []
        self.evaluated_calls: list[dict] = []

    async def create_chat_completion(self, messages, model, temperature=None, **kwargs):
        tools = kwargs.get("tools")
        judging = any(JUDGE_MARKER in str(message.get("content")) for message in messages)
        if tools and not judging and not any(tool["function"]["name"] == "agentflow_get" for tool in tools):
            self.evaluated_calls.append(
                {
                    "model": model,
                    "temperature": temperature,
                    "reasoning": kwargs.get("reasoning"),
                    "max_tokens": kwargs.get("max_tokens"),
                }
            )
        return await super().create_chat_completion(messages, model, temperature, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        # A run read by the improver quotes its judge's instructions in a tool result.
        if any(JUDGE_MARKER in str(message.get("content")) for message in messages if message.get("role") != "tool"):
            failed = self.failing is not None and self.failing in str(messages)
            return FAIL_VERDICT if failed else PASS_VERDICT, None
        if any(tool["function"]["name"] == EVAL_IMPROVER_AGENT_NAME for tool in tools or []):
            if any(message.get("role") == "tool" for message in messages):
                return "The improver answered.", None
            return None, [self._call(EVAL_IMPROVER_AGENT_NAME, {"message": "Improve this evaluation run."})]
        if not any(tool["function"]["name"] == "agentflow_get" for tool in tools):
            return ("4", None) if tools else ("Eval improvement", None)
        self.results = [str(message["content"]) for message in messages if message.get("role") == "tool"]
        if not self.steps:
            return self.answer, None
        name, arguments = self.steps.pop(0)
        return None, [self._call(name, arguments)]

    @staticmethod
    def _call(name: str, arguments: dict) -> SimpleNamespace:
        return SimpleNamespace(
            id=f"call_{uuid4().hex}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments))
        )


@pytest_asyncio.fixture
async def improver(processing_tenant, monkeypatch) -> AuthenticatedPrincipal:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    register_runtime_catalog_modules()
    register_eval_improvement(app)
    db = await get_database()
    await bootstrap_tenant(db)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    ServiceRegistry.register("llm_service", ScriptedLLM([]))
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"improver-{uuid4().hex}"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )


@pytest_asyncio.fixture
async def foreign_tenant() -> AsyncIterator[str]:
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid4().hex[:12]}"
    await clone_migrated_tenant(tenant)
    try:
        yield tenant
    finally:
        await _drop_tenant_database(TenantProvisioner(), tenant)


async def evaluated_agent(
    principal: AuthenticatedPrincipal, llm_config: dict | None = None, tools: tuple[str, ...] = ()
) -> str:
    assigned = [await ToolService.get_tool_by_name(name) for name in tools]
    agent = await AgentConfigurationService.create_agent(
        user_id=principal.user_id,
        audit_principal=principal,
        name="Evaluated" + uuid4().hex,
        description="Evaluated by the improver",
        parent_ids=[],
        tool_ids=[tool.id for tool in assigned if tool is not None],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        llm_config={"model": MODEL, "reasoning": LOW, "max_tokens": 4096} if llm_config is None else llm_config,
    )
    return agent.id


async def question_set(principal: AuthenticatedPrincipal, count: int = 2) -> str:
    return await EvaluationRunService.create_question_set(
        owner_user_id=principal.user_id,
        question_set=EvaluationQuestionSetInput(
            name=f"Improver {uuid4().hex}",
            questions=[
                EvaluationQuestionInput(
                    scenario_id=f"sum-{n}", turns=[QuestionTurn(question=f"{n} + {4 - n}?", expected_answer="4")]
                )
                for n in range(count)
            ],
        ),
    )


async def seed_run(
    principal: AuthenticatedPrincipal,
    *,
    agent_id: str,
    judge_agent_id: str | None = None,
    trials: int = 1,
    questions: int = 2,
) -> str:
    if judge_agent_id is None:
        judge = await AgentDefinitionStore(await get_database()).get_agent_by_name("EvaluationJudgeAgent")
        assert judge is not None
        judge_agent_id = judge.id
    return await EvaluationRunService.create_run(
        question_set_ids=[await question_set(principal, count=questions)],
        agent_id=agent_id,
        candidates=[CONFIG],
        judge_agent_id=judge_agent_id,
        judge=CONFIG,
        execution_principal=principal,
        idempotency_key=uuid4().hex,
        repeat_questions=trials,
        max_cost_usd=Decimal(1),
    )


async def execute(run_id: str, principal: AuthenticatedPrincipal) -> None:
    """Process a queued run through the real evaluation worker path against the scripted provider."""
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.active_job_id
    ownership = await mark_processing(run.active_job_id)
    assert ownership is not None
    await evals_endpoint.execute_evaluation_run(
        run_id=run_id,
        current_user=principal,
        pending_items=await job_store.get_pending_items(run.active_job_id, limit=50),
        ownership=ownership,
    )
    assert await mark_completed(ownership)


async def chat(
    principal,
    steps,
    *,
    approve=True,
    agent_id=EVAL_IMPROVER_AGENT_ID,
    answer="Done.",
    while_waiting=None,
    conversation_id=None,
):
    """One user turn with the improver, or with an agent that delegates to it, in a new conversation or the given
    one; returns the improver's tool results and the approvals it asked for with previews."""
    llm = ScriptedLLM(steps, answer=answer)
    ServiceRegistry.register("llm_service", llm)
    manager = get_approval_manager()
    register = manager.register_pending_request
    required_event = executable_approval._ApprovalGate.required_event
    asked, previews = [], []

    def card(gate, *, tool_id, approval_preview, execution_safety):
        previews.append(approval_preview)
        return required_event(
            gate, tool_id=tool_id, approval_preview=approval_preview, execution_safety=execution_safety
        )

    async def user_response(_manager, pending, *, escalate_on_timeout=False):
        future = await register(pending, escalate_on_timeout=escalate_on_timeout)
        asked.append((pending.tool_name, pending.arguments))
        if while_waiting is not None:
            await while_waiting()
        await manager.respond_to_approval(
            pending.id, ApprovalStatus.APPROVED if approve else ApprovalStatus.DENIED, principal.user_id
        )
        return future

    with pytest.MonkeyPatch.context() as patch:
        # On the class: undoing a patch on the shared instance would leave an attribute that hides later class patches.
        patch.setattr(type(manager), "register_pending_request", user_response)
        patch.setattr(executable_approval._ApprovalGate, "required_event", card)
        await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(
                message="Improve this evaluation run.",
                message_id=f"message_{uuid4().hex}",
                stream=False,
                origin_type="user_chat",
                conversation_id=conversation_id,
            ),
            id=agent_id,
            current_user=principal,
            credentials=None,
        )
    return llm.results, [(*ask, preview) for ask, preview in zip(asked, previews, strict=True)]


async def lock_budget(principal: AuthenticatedPrincipal, budget: str) -> None:
    row = await ToolService.get_tool_by_name("launch_eval_run")
    assert row is not None
    await tools_endpoint.update_tool(
        tools_endpoint.ToolUpdateRequest(locked_arguments={"auto_approve_budget_usd": budget}), row.id, principal
    )


@asynccontextmanager
async def authoring(principal: AuthenticatedPrincipal) -> AsyncIterator[AsyncClient]:
    """The public authoring API as ``principal``."""
    api = FastAPI()
    api.add_exception_handler(ApiError, api_error_handler)
    for endpoint in (agents_endpoint, prompt_blocks_endpoint, skills_endpoint):
        api.include_router(endpoint.router, prefix=API_PREFIX)
    api.dependency_overrides[get_current_principal] = lambda: principal
    api.dependency_overrides[get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
        yield client


async def revise_resources(principal: AuthenticatedPrincipal, agent_id: str) -> tuple[str, str]:
    """Revise the agent, and create then revise a prompt block and a skill with a support file, through the public
    API so each has a stored revision 1."""
    async with authoring(principal) as client:
        block = await client.post(
            f"{API_PREFIX}/prompt-blocks",
            json={"name": "improver_" + uuid4().hex[:8], "body": "Answer briefly.", "agents": ["MainAgent"]},
        )
        skill = await client.post(
            f"{API_PREFIX}/skills",
            json={
                "name": "improver-" + uuid4().hex[:8],
                "description": "Answers arithmetic",
                "body": "Add the numbers.",
                "files": {"notes.md": "Carry the one."},
            },
        )
        assert block.status_code == 201, block.text
        assert skill.status_code == 201, skill.text
        block_id, skill_id = block.json()["id"], skill.json()["id"]
        revisions = [
            await client.patch(f"{API_PREFIX}/agents/{agent_id}", json={"description": "Revised"}),
            await client.patch(
                f"{API_PREFIX}/prompt-blocks/{block_id}", json={"body": "Answer in one line.", "expected_revision": 1}
            ),
            await client.patch(f"{API_PREFIX}/skills/{skill_id}", json={"body": "Add the numbers carefully."}),
        ]
    assert [revision.status_code for revision in revisions] == [200, 200, 200], [r.text for r in revisions]
    return block_id, skill_id


async def seed_request_snapshot(principal: AuthenticatedPrincipal, conversation_id: str, call_id: str) -> None:
    """The provider request a scripted call does not record, persisted the way the LLM service records one."""
    usage_event_key = f"usage_{uuid4().hex}"
    messages = [{"role": "user", "content": "0 + 4?"}]
    system_bytes, message_bytes = _redacted_canonical_bytes([]), _redacted_canonical_bytes(messages)
    async with get_async_session() as session:
        await session.execute(
            text(
                "INSERT INTO llm_usage_events (tenant_name, principal_type, provider, model_name, pricing_version, "
                "usage_event_key, call_id, conversation_id, success, "
                + CANONICAL_USAGE_COLUMNS_SQL
                + ") VALUES (:tenant_name, 'human', 'openai', :model, 'test-pricing', "
                ":usage_event_key, :call_id, :conversation_id, true, " + CANONICAL_USAGE_VALUES_SQL + ")"
            ),
            {
                "tenant_name": principal.tenant_name,
                "model": MODEL,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "conversation_id": conversation_id,
                **canonical_usage_params(tenant_name=principal.tenant_name, created_at=None),
            },
        )
        await _record_llm_request_snapshot(
            {
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "system_hash": _sha256(system_bytes).hex(),
                "system_blob_b64": compress_b64(system_bytes),
                "system_byte_size": len(system_bytes),
                "messages_hash": _sha256(message_bytes).hex(),
                "messages_blob_b64": compress_b64(message_bytes),
                "messages_byte_size": len(message_bytes),
                "params": {"model": MODEL},
                "history_scope": "conversation",
            },
            session=session,
        )
        await session.commit()


async def test_reads_every_allowlisted_route_in_process_without_locked_argument_values(improver, monkeypatch):
    """Fails if any allowlisted route cannot be read in process as the user, or if a workspace-locked argument value
    reaches the model through any of them."""
    # /models probes both configured providers. Own the HTTP responses on this test's loop.
    install_provider_model_listing(monkeypatch, {"openai": {"gpt-5.4-mini"}, "anthropic": {"claude-sonnet-4-6"}})
    await lock_budget(improver, LOCKED_BUDGET_SENTINEL)
    agent_id = await evaluated_agent(improver)
    block_id, skill_id = await revise_resources(improver, agent_id)
    run_id = await seed_run(improver, agent_id=agent_id)
    await execute(run_id, improver)
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.status == "completed"
    conversation_id = run.questions[0].candidate_attempts[0].conversation_id
    assert conversation_id is not None
    async with get_async_session() as session:
        conversation_run_id = await session.scalar(
            select(ConversationRun.id).where(ConversationRun.conversation_id == conversation_id)
        )
        call_id = await session.scalar(
            select(ExecutionMetric.call_id).where(ExecutionMetric.conversation_id == conversation_id)
        )
    assert conversation_run_id is not None and call_id is not None
    await seed_request_snapshot(improver, conversation_id, call_id)
    async with get_async_session() as session:
        await session.execute(
            text(
                "UPDATE execution_metrics SET custom_metrics = custom_metrics || CAST(:m AS jsonb) WHERE call_id = :c"
            ),
            {"m": json.dumps(DEBUG_CONTEXT_USAGE), "c": call_id},
        )
        await session.commit()
    ids = {
        "run_id": run_id,
        "question_set_id": run.question_set_ids[0],
        "conversation_id": conversation_id,
        "call_id": call_id,
        "agent_id": agent_id,
        "prompt_block_id": block_id,
        "skill_id": skill_id,
        "file_path": "notes.md",
        "tool_id": (await ToolService.get_tool_by_name("launch_eval_run")).id,
        "artifact_type_id": (await artifact_types_endpoint.list_artifact_types(improver))[0].id,
    }
    runtime = ApplicationEvalImprovement(app)

    failures, results = {}, []
    for route in READ_ROUTES:
        route_ids = ids if not route.startswith("/conversations/") else {**ids, "run_id": conversation_run_id}
        path = route.replace("{file_path:path}", "{file_path}").format(**route_ids, revision=1)
        try:
            results.append(json.dumps(await runtime.get(API_PREFIX + path, {}, improver)))
        except ToolError as exc:
            failures[route] = f"{exc.error_type}: {exc}"

    assert failures == {}
    assert not any(LOCKED_BUDGET_SENTINEL in result for result in results)


async def test_chat_reads_as_the_user_and_refuses_other_routes_and_tenants(improver, foreign_tenant):
    """Fails if the improver cannot read and tabulate an eval run in chat, or if it can read a credential route or
    another tenant's run."""
    run_id = await seed_run(improver, agent_id=await evaluated_agent(improver))
    async with tenant_context(foreign_tenant):
        foreign = authenticated_principal_fixture(
            user_id=canonical_test_user_id(f"foreign-{uuid4().hex}"), tenant_name=foreign_tenant
        )
        foreign_run_id = await seed_run(foreign, agent_id="foreign-agent", judge_agent_id="foreign-judge")

    results, asked = await chat(
        improver,
        [
            ("agentflow_get", {"path": f"/api/v1/evals/runs/{run_id}"}),
            ("agentflow_get", {"path": "/api/v1/llm/config"}),
            ("agentflow_get", {"path": f"/api/v1/evals/runs/{foreign_run_id}"}),
            ("agentflow_get_table", {"path": f"/api/v1/evals/runs/{run_id}", "rows": "questions[]"}),
        ],
    )

    run, credentials, foreign_read, table = results
    assert json.loads(run)["id"] == run_id
    assert "NOT_ALLOWED" in credentials
    assert "not_found" in foreign_read and foreign_run_id in foreign_read
    assert "cr_" in table
    assert asked == []


async def test_chat_reads_the_evaluated_agents_context_and_opens_an_available_item(improver):
    """Fails if the improver cannot read the evaluated agent's context in chat or open an item it lists as available,
    or if a locked argument value reaches it through either."""
    await lock_budget(improver, LOCKED_BUDGET_SENTINEL)
    agent_id = await evaluated_agent(improver, tools=("launch_eval_run",))
    full_context = await ApplicationEvalImprovement(app).get(f"{API_PREFIX}/agents/{agent_id}/context", {}, improver)
    assert LOCKED_BUDGET_SENTINEL not in json.dumps(full_context)
    artifact_types = full_context["available"]["artifact_types"]
    available = artifact_types["items"][0]

    results, asked = await chat(
        improver,
        [
            (
                "agentflow_get",
                {
                    "path": f"/api/v1/agents/{agent_id}/context",
                    "fields": ["id", "prompt.blocks[].name", "tools[].name", "tools[].locked_arguments"],
                },
            ),
            ("agentflow_get", {"path": artifact_types["route"].replace("{id}", available["id"])}),
        ],
    )

    context, opened = (json.loads(result) for result in results)
    assert context["id"] == agent_id
    assert "soul" in [block["name"] for block in context["prompt"]["blocks"]]
    launch = next(tool for tool in context["tools"] if tool["name"] == "launch_eval_run")
    assert launch["locked_arguments"] == ["auto_approve_budget_usd"]
    assert opened["id"] == available["id"] and "body" in opened
    assert not any(LOCKED_BUDGET_SENTINEL in result for result in results)
    assert asked == []


async def test_reads_keep_only_the_requested_fields_and_name_the_fields_of_a_missing_path(improver):
    """Fails if fields does not reduce a read or a table to the listed paths, if a reduced report loses agent_now, or
    if an unknown path is not refused with the fields available where it stops."""
    run_id = await seed_run(improver, agent_id=await evaluated_agent(improver))
    await execute(run_id, improver)
    report_path = f"/api/v1/evals/runs/{run_id}/report"

    (report, missing, table), _ = await chat(
        improver,
        [
            ("agentflow_get", {"path": report_path, "fields": ["status", "candidates[].passed_attempts"]}),
            ("agentflow_get", {"path": report_path, "fields": ["candidates[].pass_rate"]}),
            (
                "agentflow_get_table",
                {"path": f"/api/v1/evals/runs/{run_id}", "rows": "questions[]", "fields": ["questions[].scenario_id"]},
            ),
        ],
    )

    reduced = json.loads(report)
    assert reduced == {"agent_now": reduced["agent_now"], "status": "completed", "candidates": [{"passed_attempts": 2}]}
    assert reduced["agent_now"]["model_id"] == MODEL
    assert "VALIDATION_ERROR" in missing and "'candidates[].pass_rate'" in missing and "passed_attempts" in missing
    assert "cr_" in table and "scenario_id" in table and "question_set_id" not in table


@pytest.mark.parametrize(("budget", "expected_asks"), [("1.5", [False, True, False]), (None, [True, True, True])])
async def test_launches_unasked_within_the_auto_approve_budget_and_asks_beyond_it(improver, budget, expected_asks):
    """Fails if a launch within the locked budget of unasked launches waits for approval, if one beyond it (or any
    launch without a budget) runs unasked, if an approved launch counts against the budget, if a launch lacks the
    agent as configured at position 0, or if a source-run launch does not reuse its selected questions, question
    sets and judge."""
    agent_id = await evaluated_agent(improver)
    source_id = await seed_run(improver, agent_id=agent_id)
    source = await EvaluationRunService.get_run(run_id=source_id)
    assert source is not None
    if budget is not None:
        await lock_budget(improver, budget)
    launches = [
        {
            "agent_id": agent_id,
            "candidates": [{"model_id": MODEL, "reasoning": {"mode": "effort", "effort": effort}, "label": label}],
            "max_cost_usd": cost,
            "reason": REASON,
            "source_run_id": source_id,
            "source_question_ids": [source.questions[1].id],
        }
        for label, effort, cost in (("First", "high", "1"), ("Second", "medium", "1"), ("Third", "high", "0.5"))
    ]

    results, asked = await chat(improver, [("launch_eval_run", launch) for launch in launches])

    assert [arguments["candidates"] for _, arguments, _ in asked] == [
        launch["candidates"] for launch, ask in zip(launches, expected_asks, strict=True) if ask
    ]
    for result, launch in zip(results, launches, strict=True):
        queued = json.loads(result)
        assert [(c["candidate_position"], c["label"], c["model_id"]) for c in queued["candidates"]] == [
            (0, "Baseline", MODEL),
            (1, launch["candidates"][0]["label"], MODEL),
        ]
        assert queued["candidates"][0]["reasoning"].items() >= LOW.items()
        assert queued["candidates"][0]["overrides"] is None
        run = await EvaluationRunService.get_run(run_id=queued["run_id"])
        assert run is not None and run.max_cost_usd == Decimal(launch["max_cost_usd"])
        assert [question.turns for question in run.questions] == [source.questions[1].turns]
        assert run.question_set_ids == source.question_set_ids
        assert (run.judge_model_id, run.judge_reasoning) == (source.judge_model_id, source.judge_reasoning)


async def test_concurrent_reads_each_run_as_their_own_caller(improver, monkeypatch):
    """Fails if two reads in flight at once through the shared reads application can swap callers."""
    both_started = asyncio.Barrier(2)
    api = FastAPI()

    @api.get(f"{API_PREFIX}/caller", dependencies=[Depends(both_started.wait)])
    async def caller(principal: AuthenticatedPrincipal = Depends(get_current_principal)) -> str:
        return principal.user_id

    monkeypatch.setattr("app.eval_improvement.READ_ROUTES", ("/caller",))
    runtime = ApplicationEvalImprovement(api)
    other = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"other-{uuid4().hex}"), tenant_name=improver.tenant_name
    )
    assert other.user_id != improver.user_id

    reads = await asyncio.gather(*(runtime.get(f"{API_PREFIX}/caller", {}, user) for user in (improver, other)))

    assert reads == [improver.user_id, other.user_id]


async def test_waits_for_a_run_and_returns_its_report_only_when_finished(improver):
    """Fails if waiting on an unfinished run does not return its status and attempt counts when the wait ends, or
    if a finished run does not return its report, or if the report or the run detail counts repeated trials as more
    questions or does not say which question and trial each row is, or if the report does not list every failing
    attempt with the judge's reason."""
    run_id = await seed_run(improver, agent_id=await evaluated_agent(improver), trials=2)
    wait = ("wait_for_eval_run", {"run_id": run_id, "max_wait_seconds": 0})

    (pending,), _ = await chat(improver, [wait])
    ServiceRegistry.register("llm_service", ScriptedLLM([], failing="1 + 3?"))
    await execute(run_id, improver)
    (finished,), _ = await chat(improver, [wait])
    detail = await ApplicationEvalImprovement(app).get(f"{API_PREFIX}/evals/runs/{run_id}", {}, improver)

    assert json.loads(pending) == {"finished": False, "status": "queued", "attempts": {"pending": 4}}
    result = json.loads(finished)
    report = result["report"]
    assert result["finished"] is True
    assert report["status"] == "completed" and report["candidates"][0]["passed_attempts"] == 2
    assert report["candidates"][0]["failures"] == [
        {"question_id": row["question_id"], "scenario_id": "sum-1", "reason": "Adds an explanation."}
        for row in report["questions"]
        if row["scenario_id"] == "sum-1"
    ]
    assert (report["question_count"], report["trials_per_question"], report["planned_attempts"]) == (2, 2, 4)
    for rows in (report["questions"], detail["questions"]):
        assert [(row["scenario_id"], row["question_position"], row["trial_number"]) for row in rows] == [
            ("sum-0", 0, 1),
            ("sum-0", 0, 2),
            ("sum-1", 1, 1),
            ("sum-1", 1, 2),
        ]


async def launch_run(principal: AuthenticatedPrincipal, agent_id: str, candidate: dict, questions: int) -> dict:
    (launched,), _ = await chat(
        principal,
        [
            (
                "launch_eval_run",
                {
                    "agent_id": agent_id,
                    "candidates": [candidate],
                    "max_cost_usd": "1",
                    "reason": REASON,
                    "question_set_ids": [await question_set(principal, count=questions)],
                },
            )
        ],
    )
    return json.loads(launched)


async def launch_and_execute(principal: AuthenticatedPrincipal, agent_id: str, candidate: dict, questions: int) -> dict:
    queued = await launch_run(principal, agent_id, candidate, questions)
    await execute(queued["run_id"], principal)
    return queued


async def test_apply_configuration_always_asks_even_when_the_workspace_turns_approval_off(improver):
    """Fails if adopting a configuration runs without the user's approval, even after the workspace turns the tool's
    approval off, or if a denied adoption creates an agent."""
    agent_id = await evaluated_agent(improver)
    queued = await launch_and_execute(
        improver, agent_id, {"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "high"}}, 1
    )
    row = await ToolService.get_tool_by_name("apply_configuration")
    assert row is not None
    await tools_endpoint.update_tool(tools_endpoint.ToolUpdateRequest(approval_required=False), row.id, improver)
    name = f"Improved {uuid4().hex[:8]}"
    apply = {"run_id": queued["run_id"], "candidate_position": 1, "mode": "new_agent", "name": name, "reason": REASON}

    results, asked = await chat(improver, [("apply_configuration", apply)], approve=False)

    assert [(tool, arguments) for tool, arguments, _ in asked] == [("apply_configuration", apply)]
    assert "denied" in results[0].lower() or "rejected" in results[0].lower()
    assert await AgentDefinitionStore(await get_database()).get_agent_by_name(name) is None


async def test_launches_labeled_candidate_overrides_and_applies_the_winner_in_place(improver):
    """Fails if a rejected launch does not tell the model which field to fix, if a block for the user
    turn is accepted, if a launched candidate loses its label
    or overrides, if the apply preview omits the agent, its revision, what changes and every candidate's scores, or
    if an approved in-place apply does not change the evaluated agent to the candidate's configuration at its next
    revision with a rollback receipt, or if an approved rollback does not restore the agent, shows
    anything but the values the agent runs with before and after, claims or makes a change to a tool a deploy added
    since the apply, or runs twice."""
    db = await get_database()
    agent_id = await evaluated_agent(improver, tools=("generate_image",))
    assigned = [
        await ToolService.get_tool_by_name(name)
        for name in await AgentAssignmentStore(db).get_agent_tool_configs(agent_id)
    ]
    block = "number_only_" + uuid4().hex[:8]
    unnamed = {
        "model_id": MODEL,
        "reasoning": LOW,
        "overrides": {"prompt_blocks": {"unsaved": [{"body": "Answer briefly."}]}},
    }
    (rejected,), _ = await chat(
        improver,
        [("launch_eval_run", {"agent_id": agent_id, "candidates": [unnamed], "max_cost_usd": "1", "reason": REASON})],
    )
    assert "candidates.0.overrides.prompt_blocks.unsaved.0.name" in rejected
    in_user_turn = {
        "overrides": {"prompt_blocks": {"unsaved": [{"name": block, "body": "Answer briefly.", "message": "user"}]}}
    }
    (rejected,), asked = await chat(
        improver,
        [
            (
                "launch_eval_run",
                {"agent_id": agent_id, "candidates": [in_user_turn], "max_cost_usd": "1", "reason": REASON},
            )
        ],
    )
    assert asked == [] and "candidates.0.overrides.prompt_blocks.unsaved.0.message" in rejected
    overrides = {
        "runtime_overrides": {"temperature": 1.0, "frequency_penalty": 0.5},
        "tools": {"remove": [tool.id for tool in assigned if tool is not None and tool.name == "generate_image"]},
        "prompt_blocks": {
            "unsaved": [
                {"name": block, "body": "Answer with the number only.", "message": "system", "scope": "conversation"}
            ]
        },
    }
    queued = await launch_and_execute(
        improver, agent_id, {"model_id": MODEL, "reasoning": LOW, "label": "Number only", "overrides": overrides}, 1
    )
    candidates = {candidate["candidate_position"]: candidate for candidate in queued["candidates"]}
    assert (candidates[0]["label"], candidates[0]["overrides"]) == ("Baseline", None)
    assert candidates[1]["label"] == "Number only"
    assert candidates[1]["overrides"]["runtime_overrides"] == {"temperature": 1.0, "frequency_penalty": 0.5}
    assert [added["name"] for added in candidates[1]["overrides"]["prompt_blocks"]["unsaved"]] == [block]
    evaluated = await AgentDefinitionStore(db).get_agent(agent_id)
    agent_name, revision = evaluated.name, evaluated.revision
    changes = [
        {"setting": "frequency_penalty", "from": 0.0, "to": 0.5},
        {"resource": "tools", "added": [], "removed": [{"name": "Generate Image"}]},
        {
            "resource": "prompt_blocks",
            "added": [{"name": block, "body": "Answer with the number only."}],
            "removed": [],
        },
    ]
    apply = {"run_id": queued["run_id"], "candidate_position": 1, "mode": "in_place", "reason": REASON}

    applied, asked = await chat(improver, [("apply_configuration", apply)])

    [(tool, arguments, preview)] = asked
    assert (tool, arguments) == ("apply_configuration", apply)
    candidate_setup = {"model_id": MODEL, "reasoning": LOW}
    results = {"passed_attempts": 1, "scored_attempts": 1, "planned_attempts": 1, "pass_rate": 1.0, "cost_usd": None}
    assert {
        **preview,
        "results": {side: {**result, "latency_seconds": None} for side, result in preview["results"].items()},
        "comparison": {**preview["comparison"], "latency_multiple": None},
    } == {
        "kind": "evaluation_apply",
        "reason": REASON,
        "mode": "in_place",
        "agent_name": f"{agent_name} Agent",
        "new_agent_name": None,
        "run": {"run_id": queued["run_id"], "name": None, "status": "completed"},
        "candidate": {"label": "Number only", **candidate_setup},
        "changes": changes,
        "results": dict.fromkeys(("baseline", "candidate"), {**results, "latency_seconds": None}),
        "comparison": {
            "question_count": 1,
            "trials_per_question": 1,
            "cost_multiple": None,
            "latency_multiple": None,
            "tuned_on_runs": [],
            "unseen": {"status": "no_source_run"},
        },
    }
    receipt = json.loads(applied[0])["agent"]["source_change"]
    assert (receipt["origin"], receipt["session_id"], receipt["after_revision"]) == (
        "evaluation_run",
        queued["run_id"],
        revision + 1,
    )
    updated = await AgentDefinitionStore(db).get_agent(agent_id)
    assert updated.revision == revision + 1 and updated.llm_config["temperature"] == 1.0
    config = await (await get_prompt_config_service()).get_effective_prompt_config(
        agent_id=agent_id, user_id=improver.user_id
    )
    assert config is not None and block in config["block_ids"]

    deployed_tool = str(uuid4())
    async with get_async_session() as session:
        session.add(
            ToolModel(
                is_public=True,
                id=deployed_tool,
                name="default_" + deployed_tool[:8],
                description="New",
                source="system",
            )
        )
        await session.flush()
        session.add(AgentTools(agent_id=agent_id, tool_id=deployed_tool, config={}, assignment_source="system_default"))
        await session.commit()
    rollback = {"agent_id": agent_id, "change_id": receipt["id"]}
    rolled_back, asked = await chat(improver, [("rollback_configuration", rollback)])

    [(tool, arguments, preview)] = asked
    assert (tool, arguments) == ("rollback_configuration", rollback)
    assert preview == {
        "kind": "evaluation_configuration_rollback",
        "agent_name": f"{agent_name} Agent",
        "applied_at": datetime.fromisoformat(receipt["created_at"]).isoformat(),
        "changes": [
            {"setting": "frequency_penalty", "from": 0.5, "to": 0.0},
            {"resource": "tools", "added": [{"name": "Generate Image"}], "removed": []},
            {"resource": "prompt_blocks", "added": [], "removed": [{"name": block}]},
        ],
    }
    assert json.loads(rolled_back[0])["rollback_revision"] == revision + 2
    restored = await AgentDefinitionStore(db).get_agent(agent_id)
    assert restored.revision == revision + 2 and restored.llm_config.get("temperature") != 1.0
    config = await (await get_prompt_config_service()).get_effective_prompt_config(
        agent_id=agent_id, user_id=improver.user_id
    )
    assert config is not None and block not in config["block_ids"]
    async with get_async_session() as session:
        assigned = await session.scalars(
            select(AgentTools.tool_id).where(AgentTools.agent_id == agent_id, AgentTools.archived_at.is_(None))
        )
        assert deployed_tool in {str(tool_id) for tool_id in assigned}
    (refused,), asked = await chat(improver, [("rollback_configuration", rollback)])
    assert asked == [] and "already rolled back" in refused


async def set_answer_seconds(run_id: str, seconds: dict[int, float]) -> None:
    """Give every candidate execution of the run the duration ``seconds`` names for its position."""
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None
    async with get_async_session() as session:
        for question in run.questions:
            for attempt in question.candidate_attempts:
                await session.execute(
                    update(ExecutionMetric)
                    .where(ExecutionMetric.conversation_id == attempt.conversation_id)
                    .values(duration_ms=int(seconds[attempt.candidate_position] * 1000))
                )
        await session.commit()


async def launch_conversation(run_id: str) -> str:
    """The conversation whose improver launched ``run_id``, from its evaluation request key."""
    async with get_async_session() as session:
        key = await session.scalar(
            select(EvaluationRequestReceipt.idempotency_key).where(EvaluationRequestReceipt.run_id == run_id)
        )
    assert key is not None and key.startswith("eval-improver:")
    return key.split(":")[1]


async def test_apply_preview_weighs_cost_and_time_against_the_baseline_and_scores_unseen_questions(improver):
    """Fails if the apply approval does not carry, from the run's own results, each side's pass rate, the questions
    and trials behind them, the candidate's time multiple of the baseline's, an unmeasured cost multiple as unknown,
    the runs the improvement could have tuned on (the source run its launches named and the runs it launched before)
    and the candidate's verdicts on only the questions none of them asked, or if a conversation whose launches named
    no source run does not say so."""
    agent_id = await evaluated_agent(improver)
    source_run = await seed_run(improver, agent_id=agent_id, questions=1)
    await execute(source_run, improver)
    thorough = {"model_id": MODEL, "reasoning": HIGH, "label": "Thorough"}
    from_source = {
        "agent_id": agent_id,
        "candidates": [thorough],
        "max_cost_usd": "1",
        "reason": REASON,
        "source_run_id": source_run,
    }
    results, _ = await chat(improver, [("launch_eval_run", from_source)])
    tuned = json.loads(results[-1])["run_id"]
    await execute(tuned, improver)
    conversation_id = await launch_conversation(tuned)
    on_set = {**from_source, "source_run_id": None, "question_set_ids": [await question_set(improver, count=2)]}
    results, _ = await chat(improver, [("launch_eval_run", on_set)], conversation_id=conversation_id)
    confirming = json.loads(results[-1])["run_id"]
    ServiceRegistry.register("llm_service", ScriptedLLM([], failing="1 + 3?"))
    await execute(confirming, improver)
    await set_answer_seconds(confirming, {0: 2.0, 1: 1.6})
    apply = {"run_id": confirming, "candidate_position": 1, "mode": "in_place", "reason": REASON}

    _, asked = await chat(improver, [("apply_configuration", apply)], approve=False, conversation_id=conversation_id)
    _, asked_elsewhere = await chat(improver, [("apply_configuration", apply)], approve=False)

    [(_, _, preview)] = asked
    assert [preview["results"][side]["pass_rate"] for side in ("baseline", "candidate")] == [0.5, 0.5]
    assert preview["comparison"] == {
        "question_count": 2,
        "trials_per_question": 1,
        "cost_multiple": None,
        "latency_multiple": 0.8,
        "tuned_on_runs": [{"run_id": source_run, "name": None}, {"run_id": tuned, "name": None}],
        "unseen": {
            "status": "measured",
            "question_count": 1,
            "passed_attempts": 0,
            "scored_attempts": 1,
            "planned_attempts": 1,
        },
    }
    [(_, _, elsewhere)] = asked_elsewhere
    assert (elsewhere["comparison"]["tuned_on_runs"], elsewhere["comparison"]["unseen"]) == (
        [],
        {"status": "no_source_run"},
    )


async def test_in_place_apply_is_refused_without_asking_when_the_agent_changed_after_the_run(improver):
    """Fails if an in-place apply asks for approval, or changes the agent, after the agent's configuration changed
    since the run captured it, or if the model is not told why."""
    db = await get_database()
    agent_id = await evaluated_agent(improver)
    queued = await launch_and_execute(
        improver, agent_id, {"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "high"}}, 1
    )
    await AgentConfigurationService.update_agent(
        agent_id, {"description": "Changed after the run"}, audit_principal=improver
    )
    revision = (await AgentDefinitionStore(db).get_agent(agent_id)).revision

    (refused,), asked = await chat(
        improver,
        [
            (
                "apply_configuration",
                {"run_id": queued["run_id"], "candidate_position": 1, "mode": "in_place", "reason": REASON},
            )
        ],
    )

    assert asked == []
    assert "status" in refused and "409" in refused
    assert (await AgentDefinitionStore(db).get_agent(agent_id)).revision == revision


async def test_an_agent_on_inherited_settings_is_compared_applied_and_rolled_back_as_its_chats_run(
    improver, monkeypatch
):
    """Fails if the baseline, or a candidate that changes only a prompt block, is sent a model, reasoning,
    temperature or output limit other than the ones the agent's chats send, if applying that candidate pins the
    workspace default model on the agent, if a candidate that changes only reasoning is not applied as its card says,
    or if a rollback does not name and restore exactly what the agent had."""
    default = "openai/gpt-5.4"
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(enabled={MODEL, default}, default_model=default),
        tenant_id=improver.tenant_name,
    )
    db = await get_database()
    agent_id = await evaluated_agent(improver, {"max_tokens": 4096, "temperature": 1.0})
    block = {"name": "brief_" + uuid4().hex[:8], "body": "Answer briefly."}
    launch = {
        "agent_id": agent_id,
        "candidates": [
            {"label": "Briefer", "overrides": {"prompt_blocks": {"unsaved": [block]}}},
            {"label": "Harder", "reasoning": {"mode": "effort", "effort": "high"}},
        ],
        "max_cost_usd": "1",
        "reason": REASON,
        "question_set_ids": [await question_set(improver, count=1)],
    }

    (launched,), [(_, _, preview)] = await chat(improver, [("launch_eval_run", launch)])
    queued = json.loads(launched)
    runs = ScriptedLLM([])
    ServiceRegistry.register("llm_service", runs)
    await execute(queued["run_id"], improver)
    chats = ScriptedLLM([])
    ServiceRegistry.register("llm_service", chats)
    await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(
            message="0 + 4?", message_id=f"message_{uuid4().hex}", stream=False, origin_type="user_chat"
        ),
        id=agent_id,
        current_user=improver,
        credentials=None,
    )

    (chat_call,) = chats.evaluated_calls
    assert (chat_call["model"], chat_call["reasoning"].mode) == (default, "enabled")
    assert runs.evaluated_calls.count(chat_call) == 2 and len(runs.evaluated_calls) == 3
    assert preview["baseline"] == queued["baseline"] == {"model_id": default, "reasoning": LOW}
    assert preview["candidates"] == [
        {
            "label": "Briefer",
            "model_id": default,
            "reasoning": LOW,
            "changes": [{"resource": "prompt_blocks", "added": [block], "removed": []}],
        },
        {
            "label": "Harder",
            "model_id": default,
            "reasoning": HIGH,
            "changes": [{"setting": "reasoning", "from": LOW, "to": HIGH}],
        },
    ]

    before = (await AgentDefinitionStore(db).get_agent(agent_id)).llm_config

    async def apply_then_roll_back(position: int) -> tuple[list, dict, list]:
        (applied,), [(_, _, card)] = await chat(
            improver,
            [
                (
                    "apply_configuration",
                    {"run_id": queued["run_id"], "candidate_position": position, "mode": "in_place", "reason": REASON},
                )
            ],
        )
        change = json.loads(applied)["agent"]["source_change"]
        changed = (await AgentDefinitionStore(db).get_agent(agent_id)).llm_config
        _, [(_, _, preview)] = await chat(
            improver, [("rollback_configuration", {"agent_id": agent_id, "change_id": change["id"]})]
        )
        assert (await AgentDefinitionStore(db).get_agent(agent_id)).llm_config == before
        return card["changes"], changed, preview["changes"]

    _, briefer, undone = await apply_then_roll_back(1)
    assert briefer.get("model") is None
    assert undone == [{"resource": "prompt_blocks", "added": [], "removed": [{"name": block["name"]}]}]
    applied, harder, undone = await apply_then_roll_back(2)
    assert applied == [{"setting": "reasoning", "from": LOW, "to": HIGH}]
    assert harder == {**before, "reasoning": HIGH}
    assert undone == [{"setting": "reasoning", "from": HIGH, "to": LOW}]


async def test_in_place_apply_requires_a_run_that_compared_with_the_agent_as_it_runs_now(improver, monkeypatch):
    """Fails if a run whose baseline is another model, or that ran before the workspace default model changed under
    the agent, is offered for approval or applied in place, if the refusal does not name both models, if a new
    agent's preview shows the change from the run's baseline instead of the current agent, if the run's report
    does not say what the agent runs now and whether the baseline is that agent, or if the improver waits on a run
    whose agent no longer exists to change."""
    default, other = "openai/gpt-5.4", "openai/gpt-5.4-nano"

    def set_default(model: str) -> None:
        use_tenant_model_policy(
            monkeypatch,
            platform_model_policy(enabled={MODEL, default, other}, default_model=model),
            tenant_id=improver.tenant_name,
        )

    set_default(default)
    db = await get_database()
    runtime = ApplicationEvalImprovement(app)
    agent_id = await evaluated_agent(improver, {"max_tokens": 4096})
    revision = (await AgentDefinitionStore(db).get_agent(agent_id)).revision
    questions = [await question_set(improver, count=1)]
    foreign = await runtime.launch_run(
        EvaluationRunCreateRequest(
            agent_id=agent_id,
            candidates=[
                EvaluationCandidateCreateRequest(model_id=other, reasoning=ReasoningConfig.from_effort("low")),
                EvaluationCandidateCreateRequest(model_id=MODEL, reasoning=ReasoningConfig.from_effort("low")),
            ],
            question_set_ids=questions,
        ),
        uuid4().hex,
        improver,
    )
    await execute(str(foreign["run_id"]), improver)
    launched = await launch_and_execute(improver, agent_id, {"model_id": MODEL}, 1)

    async def refused_in_place(run_id: str, compared: str, running: str) -> None:
        in_place = {"run_id": run_id, "candidate_position": 1, "mode": "in_place", "reason": REASON}
        (refused,), asked = await chat(improver, [("apply_configuration", in_place)])
        with pytest.raises(ToolError) as applied:
            await runtime.apply_in_place(run_id, 1, expected_revision=revision, request_id=uuid4(), principal=improver)
        assert asked == []
        for message in (refused, str(applied.value)):
            assert f"compared against {get_model_spec(compared).name} at low reasoning" in message
            assert f"now runs {get_model_spec(running).name} at low reasoning" in message

    async def agent_now(run_id: str) -> dict | None:
        path = f"{API_PREFIX}/evals/runs/{run_id}/report"
        (read, waited), _ = await chat(
            improver, [("agentflow_get", {"path": path}), ("wait_for_eval_run", {"run_id": run_id})]
        )
        report = json.loads(waited)["report"]
        assert json.loads(read)["agent_now"] == report["agent_now"]
        return report["agent_now"]

    assert await agent_now(foreign["run_id"]) == {"model_id": default, "reasoning": LOW, "is_baseline": False}
    assert await agent_now(launched["run_id"]) == {"model_id": default, "reasoning": LOW, "is_baseline": True}
    await refused_in_place(foreign["run_id"], other, default)
    for run_id, mode in ((foreign["run_id"], "new_agent"), (launched["run_id"], "in_place")):
        approval = await runtime.apply_approval(
            str(run_id),
            1,
            mode=mode,
            name=f"Copy {uuid4().hex[:8]}",
            reason=REASON,
            conversation_id=f"conv_{uuid4().hex}",
            principal=improver,
        )
        assert approval.preview["changes"] == [{"setting": "model", "from": default, "to": MODEL}]

    set_default(other)
    await refused_in_place(launched["run_id"], default, other)
    assert await agent_now(launched["run_id"]) == {"model_id": other, "reasoning": LOW, "is_baseline": False}
    assert (await AgentDefinitionStore(db).get_agent(agent_id)).revision == revision

    await AgentCatalogStore(db).delete_agent(agent_id)
    path = f"{API_PREFIX}/evals/runs/{launched['run_id']}/report"
    (read, waited), _ = await chat(
        improver, [("agentflow_get", {"path": path}), ("wait_for_eval_run", {"run_id": launched["run_id"]})]
    )
    assert json.loads(read)["agent_now"] is None
    assert "agent_not_found" in waited


async def test_a_launch_that_cannot_queue_is_refused_before_asking(improver):
    """Fails if a launch the server would reject asks the user first, wasting the approval, or if an effort the model
    does not support is refused without naming the ones it does."""
    launch = {
        "agent_id": await evaluated_agent(improver),
        "candidates": [{"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "high"}}],
        "max_cost_usd": "1",
        "reason": REASON,
        "source_run_id": "eval_" + uuid4().hex[:24],
    }

    unsupported = {**launch, "candidates": [{"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "max"}}]}

    (refused, refused_effort), asked = await chat(
        improver, [("launch_eval_run", launch), ("launch_eval_run", unsupported)]
    )

    assert asked == []
    assert "not found" in refused.lower()
    assert "supported values: ['none', 'low', 'medium', 'high', 'xhigh']" in refused_effort


async def test_follow_up_launch_runs_the_agent_as_it_is_now_after_it_changed_since_the_source_run(improver):
    """Fails if a follow-up launch from a source run is refused because the agent changed since that run, or if
    it runs anything but the agent's current configuration on the source run's questions and judge."""
    agent_id = await evaluated_agent(improver)
    source = await launch_and_execute(
        improver, agent_id, {"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "high"}}, 1
    )
    await AgentConfigurationService.update_agent(
        agent_id, {"description": "Changed after the run"}, audit_principal=improver
    )
    launch = {
        "agent_id": agent_id,
        "candidates": [{"model_id": MODEL, "reasoning": {"mode": "effort", "effort": "medium"}, "label": "Medium"}],
        "max_cost_usd": "1",
        "reason": REASON,
        "source_run_id": source["run_id"],
    }

    (launched,), asked = await chat(improver, [("launch_eval_run", launch)])

    assert [tool for tool, _, _ in asked] == ["launch_eval_run"]
    # The scripted provider records no spend, so the source run gives no estimate.
    assert asked[0][2]["estimated_cost_usd"] is None
    run = await EvaluationRunService.get_run(run_id=json.loads(launched)["run_id"])
    original = await EvaluationRunService.get_run(run_id=source["run_id"])
    assert run is not None and original is not None
    assert [question.turns for question in run.questions] == [question.turns for question in original.questions]
    assert (run.judge_model_id, run.judge_reasoning) == (original.judge_model_id, original.judge_reasoning)
    assert run.agent_configuration is not None and original.agent_configuration is not None
    current = await capture_configuration(agent_id, improver.user_id)
    assert run.agent_configuration["fingerprint"] == current.fingerprint
    assert run.agent_configuration["fingerprint"] != original.agent_configuration["fingerprint"]


async def test_a_run_whose_agent_was_edited_or_whose_candidate_is_unproven_is_refused_before_asking(improver):
    """Fails if the report still calls the run's baseline the agent after a person edits one of its prompt blocks, or
    if an apply that would be refused once approved asks first: either mode after that edit, or a new agent without a
    name, with a name in use, or from a run that is unfinished or lacks a verdict."""
    agent_id = await evaluated_agent(improver)
    agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
    assert agent is not None
    async with authoring(improver) as client:
        created = await client.post(
            f"{API_PREFIX}/prompt-blocks",
            json={"name": "improver_" + uuid4().hex[:8], "body": "Answer briefly.", "agents": [agent.name]},
        )
        assert created.status_code == 201, created.text
    finished = await launch_and_execute(improver, agent_id, {"reasoning": HIGH}, 1)
    unfinished = await launch_run(improver, agent_id, {"reasoning": HIGH}, 1)
    unjudged = await launch_and_execute(improver, agent_id, {"reasoning": HIGH}, 1)
    async with get_async_session() as session:
        await session.execute(
            text(
                "UPDATE evaluation_judge_attempts SET status = 'failed', verdict = NULL WHERE candidate_attempt_id IN ("
                "SELECT a.id FROM evaluation_candidate_attempts a JOIN evaluation_questions q ON q.id = a.question_id "
                "WHERE q.run_id = :run_id)"
            ),
            {"run_id": unjudged["run_id"]},
        )
        await session.commit()

    async def is_baseline() -> bool:
        report = await ApplicationEvalImprovement(app).run_report(finished["run_id"], improver)
        return report["agent_now"]["is_baseline"]

    async def refusal(run_id: str, position: int, mode: str, **name: str) -> str:
        arguments = {"run_id": run_id, "candidate_position": position, "mode": mode, "reason": REASON, **name}
        (refused,), asked = await chat(improver, [("apply_configuration", arguments)])
        assert asked == []
        return refused

    fresh = {"name": f"Improved {uuid4().hex[:8]}"}
    assert await is_baseline()
    assert "requires name" in await refusal(finished["run_id"], 1, "new_agent")
    assert "already in use" in await refusal(finished["run_id"], 1, "new_agent", name=agent.name)
    assert "Wait for the comparison" in await refusal(unfinished["run_id"], 1, "new_agent", **fresh)
    assert "must have a verdict" in await refusal(unjudged["run_id"], 1, "new_agent", **fresh)

    async with authoring(improver) as client:
        edited = await client.patch(
            f"{API_PREFIX}/prompt-blocks/{created.json()['id']}", json={"body": "Explain.", "expected_revision": 1}
        )
        assert edited.status_code == 200, edited.text

    assert not await is_baseline()
    assert "changed" in await refusal(finished["run_id"], 1, "new_agent", **fresh)
    assert "changed" in await refusal(finished["run_id"], 1, "in_place")


@pytest.mark.parametrize("untrusted", [True, False])
@pytest.mark.parametrize(
    ("read", "route", "rows"),
    [
        ("agentflow_get", "conversations/{conversation_id}/messages", None),
        ("agentflow_get_table", "conversations/{conversation_id}/messages", "messages[]"),
        ("agentflow_get", "evals/runs/{run_id}", None),
        ("agentflow_get_table", "evals/runs/{run_id}", "questions[].candidate_attempts[]"),
        ("agentflow_get", "evals/runs/{run_id}/report", None),
        ("wait_for_eval_run", None, None),
    ],
)
async def test_a_launch_after_reading_answers_from_a_conversation_with_untrusted_content_asks_within_the_budget(
    improver, read, route, rows, untrusted
):
    """Fails if a launch the budget covers runs unasked after the improver read a conversation that contains untrusted
    content, or the run, report or finished wait that quotes it, if its card does not say what the launch is, or if
    the same read without untrusted content makes it ask."""
    agent_id = await evaluated_agent(improver)
    run_id = await seed_run(improver, agent_id=agent_id)
    await execute(run_id, improver)
    await lock_budget(improver, "5")
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None
    conversation_id = run.questions[0].candidate_attempts[0].conversation_id
    if untrusted:
        await record_untrusted_content(
            conversation_id=conversation_id, tool_name="search_web", content_trust=UNTRUSTED_WEB, call_id="call_web"
        )
    if route is None:
        arguments = {"run_id": run_id}
    else:
        path = f"{API_PREFIX}/" + route.format(conversation_id=conversation_id, run_id=run_id)
        arguments = {"path": path} if rows is None else {"path": path, "rows": rows}
    launch = {
        "agent_id": agent_id,
        "candidates": [{"reasoning": HIGH}],
        "max_cost_usd": "1",
        "reason": REASON,
        "source_run_id": run_id,
    }

    results, asked = await chat(improver, [(read, arguments), ("launch_eval_run", launch)])

    assert (UNTRUSTED_WEB in results[0]) is untrusted
    assert [(preview["kind"], preview["reason"]) for _, _, preview in asked] == [
        ("evaluation_launch", REASON)
    ] * untrusted
    assert "run_id" in json.loads(results[1])


async def test_the_main_agent_delegates_an_improvement_to_the_improver(improver):
    """Fails if the main agent cannot hand a turn to the improver, or if the delegated improver does not read as the
    user or launches without the user's approval."""
    agent_id = await evaluated_agent(improver)
    run_id = await seed_run(improver, agent_id=agent_id)
    main_agent = await AgentDefinitionStore(await get_database()).get_agent_by_name(MAIN_AGENT_NAME)
    assert main_agent is not None
    launch = {
        "agent_id": agent_id,
        "candidates": [{"reasoning": HIGH, "label": "Harder"}],
        "max_cost_usd": "1",
        "reason": REASON,
        "source_run_id": run_id,
    }

    (read, launched), asked = await chat(
        improver,
        [("agentflow_get", {"path": f"{API_PREFIX}/evals/runs/{run_id}"}), ("launch_eval_run", launch)],
        agent_id=main_agent.id,
    )

    assert json.loads(read)["id"] == run_id
    ((tool, _, card),) = asked
    agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
    assert agent is not None and tool == "launch_eval_run"
    source = await EvaluationRunService.get_run(run_id=run_id)
    assert source is not None
    asked_set = await EvaluationRunService.get_question_set(question_set_id=source.question_set_ids[0])
    assert asked_set is not None
    assert card == {
        "kind": "evaluation_launch",
        "reason": REASON,
        "agent_name": f"{agent.name} Agent",
        "max_cost_usd": "1",
        "estimated_cost_usd": None,
        "question_count": 2,
        "trials_per_question": 1,
        "source": {"run_id": run_id, "name": None},
        "question_set_names": [asked_set.name],
        "auto_approved_usd": "0",
        "auto_approve_budget_usd": None,
        "tools_with_effects": [],
        "baseline": {"model_id": MODEL, "reasoning": LOW},
        "candidates": [
            {
                "label": "Harder",
                "model_id": MODEL,
                "reasoning": HIGH,
                "changes": [{"setting": "reasoning", "from": LOW, "to": HIGH}],
            }
        ],
    }
    assert json.loads(launched)["status"] == "queued"


async def evaluation_results(run_id: str) -> list[ArtifactInstance]:
    async with get_async_session() as session:
        return list(
            (
                await session.scalars(
                    select(ArtifactInstance).where(
                        ArtifactInstance.artifact_type == "evaluation_results",
                        ArtifactInstance.content["run_id"].astext == run_id,
                    )
                )
            ).all()
        )


async def test_the_improver_shows_a_finished_run_as_an_evaluation_results_artifact(improver):
    """Fails if the improver's answer cannot show a finished run as an evaluation_results artifact holding only the
    run id, if that artifact does not read back as written, if the run's report does not name each candidate and the
    effort its model ran with, or if an artifact is saved for a run the workspace does not have."""
    effort = {"mode": "enabled"}
    queued = await launch_and_execute(
        improver, await evaluated_agent(improver), {"model_id": MODEL, "reasoning": effort, "label": "Thinks"}, 1
    )
    run_id, missing = queued["run_id"], "eval_" + uuid4().hex
    show = '<evaluation_results>{{"run_id": "{}"}}</evaluation_results>'

    (finished,), _ = await chat(
        improver,
        [("wait_for_eval_run", {"run_id": run_id, "max_wait_seconds": 0})],
        answer="Short answers pass every question.\n" + show.format(run_id),
    )
    await chat(improver, [], answer=show.format(missing))

    [shown] = await evaluation_results(run_id)
    read = await artifacts_endpoint.get_artifact(shown.id, improver)
    assert (read.artifact_type, read.content) == ("evaluation_results", {"run_id": run_id})
    assert await evaluation_results(missing) == []
    spec = get_model_spec(MODEL)
    assert spec is not None and spec.reasoning is not None and spec.reasoning.default_effort is not None
    candidates = json.loads(finished)["report"]["candidates"]
    reasoning = ReasoningConfig.model_validate
    assert [(c["label"], reasoning(c["reasoning"]), reasoning(c["reasoning_in_use"])) for c in candidates] == [
        ("Baseline", reasoning(LOW), reasoning(LOW)),
        ("Thinks", reasoning(effort), ReasoningConfig.from_effort(spec.reasoning.default_effort)),
    ]


@pytest.mark.parametrize("effects_change_while_waiting", [False, True])
async def test_an_approved_launch_acknowledges_exactly_the_tool_effects_its_card_showed(
    improver, effects_change_while_waiting
):
    """Fails if a launch adding a tool with effects to a live run starts without asking, if the approved launch does
    not acknowledge the tools its card showed, or if it starts after those tools changed while the user decided."""
    agent_id = await evaluated_agent(improver)
    created = await question_set(improver, count=1)
    tool = await ToolService.get_tool_by_name("save_as_file")
    assert tool is not None
    candidate = {"model_id": MODEL, "reasoning": LOW, "overrides": {"tools": {"add": [str(tool.id)]}}}

    async def isolate_the_questions():
        async with get_async_session() as session:
            await session.execute(
                text(
                    "UPDATE evaluation_question_set_items SET tool_effects_mode = 'isolated' "
                    "WHERE question_set_id = :id"
                ),
                {"id": created},
            )
            await session.commit()

    await lock_budget(improver, "100")
    launch = {
        "agent_id": agent_id,
        "candidates": [candidate],
        "max_cost_usd": "1",
        "reason": REASON,
        "question_set_ids": [created],
    }
    (result,), asked = await chat(
        improver,
        [("launch_eval_run", launch)],
        while_waiting=isolate_the_questions if effects_change_while_waiting else None,
    )
    [(_, _, card)] = asked
    assert "save_as_file" in card["tools_with_effects"]
    if effects_change_while_waiting:
        assert "acknowledged_tool_effects" in result and "now []" in result, result
    else:
        run = await EvaluationRunService.get_run(run_id=json.loads(result)["run_id"])
        assert run is not None
    async with get_async_session() as session:
        attempts = await session.scalar(
            text("SELECT count(*) FROM evaluation_candidate_attempts WHERE agent_id = :id"), {"id": agent_id}
        )
    assert attempts == (0 if effects_change_while_waiting else 2)


def member(admin: AuthenticatedPrincipal, name: str) -> AuthenticatedPrincipal:
    """A signed-in user of the admin's tenant without admin scope."""
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"{name}-{uuid4().hex}"), tenant_name=admin.tenant_name
    )


async def private_tool(creator: AuthenticatedPrincipal) -> ToolModel:
    """A custom tool private to ``creator``, written through the service so no sandbox compiles it."""
    return await ToolService.create_tool(
        is_public=False,
        user_id=creator.user_id,
        name="private_" + uuid4().hex[:10],
        description="Private tool",
        function_code="export function run() { return 0; }",
        auth="service",
        sandbox_mode="sugarbun",
        export_name="run",
        param_names=[],
        args_schema={"type": "object", "properties": {}, "additionalProperties": False},
        require_approval=False,
    )


async def test_an_owner_improves_their_own_agent_through_every_tool(improver):
    """Fails if a member who created an agent cannot, through the improver, read its context, launch and wait for
    a run of it, adopt a candidate as a new agent they own, apply a candidate in place, and roll that back."""
    db = await get_database()
    owner = member(improver, "owner")
    agent_id = await evaluated_agent(owner)
    launch = {
        "agent_id": agent_id,
        "candidates": [{"model_id": MODEL, "reasoning": HIGH}],
        "max_cost_usd": "1",
        "reason": REASON,
        "question_set_ids": [await question_set(owner, count=1)],
    }

    (context, launched), asked = await chat(
        owner, [("agentflow_get", {"path": f"{API_PREFIX}/agents/{agent_id}/context"}), ("launch_eval_run", launch)]
    )
    run_id = json.loads(launched)["run_id"]
    await execute(run_id, owner)
    name = f"Owned {uuid4().hex[:8]}"
    in_place = {"run_id": run_id, "candidate_position": 1, "mode": "in_place", "reason": REASON}
    new_agent = {**in_place, "mode": "new_agent", "name": name}
    (waited, adopted, applied), _ = await chat(
        owner,
        [
            ("wait_for_eval_run", {"run_id": run_id, "max_wait_seconds": 0}),
            ("apply_configuration", new_agent),
            ("apply_configuration", in_place),
        ],
    )
    revision = (await AgentDefinitionStore(db).get_agent(agent_id)).revision
    change_id = json.loads(applied)["agent"]["source_change"]["id"]
    (rolled_back,), _ = await chat(owner, [("rollback_configuration", {"agent_id": agent_id, "change_id": change_id})])

    assert json.loads(context)["id"] == agent_id
    assert [tool for tool, _, _ in asked] == ["launch_eval_run"]
    assert json.loads(waited)["finished"] is True
    created = await AgentDefinitionStore(db).get_agent(json.loads(adopted)["agent"]["agent_id"])
    assert (created.name, created.created_by_user_id) == (name, owner.user_id)
    assert json.loads(rolled_back)["rollback_revision"] == revision + 1
    assert (await AgentDefinitionStore(db).get_agent(agent_id)).llm_config["reasoning"] == LOW


async def test_the_improver_refuses_a_member_on_another_users_agent_and_lets_an_admin_act(improver, monkeypatch):
    """Fails if a member can, through the improver, read the context of an agent another user created, or launch,
    wait for, apply in place, adopt as a new agent or roll back on it, if any refused step asks or changes anything,
    or if a tenant admin cannot act on that agent; or if a run report shows a member how an agent they cannot see
    runs now."""
    db = await get_database()
    owner, outsider = member(improver, "owner"), member(improver, "outsider")
    agent_id = await evaluated_agent(owner)
    run_id = (await launch_and_execute(owner, agent_id, {"model_id": MODEL, "reasoning": HIGH}, 1))["run_id"]
    in_place = {"run_id": run_id, "candidate_position": 1, "mode": "in_place", "reason": REASON}
    (applied,), _ = await chat(owner, [("apply_configuration", in_place)])
    change = {"agent_id": agent_id, "change_id": json.loads(applied)["agent"]["source_change"]["id"]}
    revision = (await AgentDefinitionStore(db).get_agent(agent_id)).revision
    name = f"Taken {uuid4().hex[:8]}"

    refused, asked = await chat(
        outsider,
        [
            ("agentflow_get", {"path": f"{API_PREFIX}/agents/{agent_id}/context"}),
            (
                "launch_eval_run",
                {
                    "agent_id": agent_id,
                    "candidates": [{"model_id": MODEL, "reasoning": LOW}],
                    "max_cost_usd": "1",
                    "reason": REASON,
                    "source_run_id": run_id,
                },
            ),
            ("wait_for_eval_run", {"run_id": run_id, "max_wait_seconds": 0}),
            ("apply_configuration", in_place),
            ("apply_configuration", {**in_place, "mode": "new_agent", "name": name}),
            ("rollback_configuration", change),
        ],
    )

    assert asked == []
    assert len(refused) == 6
    for result in refused:
        assert "agent_configuration_forbidden" in result, result
    assert (await AgentDefinitionStore(db).get_agent(agent_id)).revision == revision
    assert await AgentDefinitionStore(db).get_agent_by_name(name) is None
    async with get_async_session() as session:
        launches = await session.scalar(
            select(func.count())
            .select_from(EvaluationRequestReceipt)
            .where(EvaluationRequestReceipt.owner_user_id == outsider.user_id)
        )
    assert launches == 0
    (rolled_back,), asked = await chat(improver, [("rollback_configuration", change)])
    assert [tool for tool, _, _ in asked] == ["rollback_configuration"]
    assert json.loads(rolled_back)["rollback_revision"] == revision + 1

    declare_admin_only(monkeypatch, ResourceAuthorAgent)
    restricted = await AgentDefinitionStore(db).get_agent_by_name(ResourceAuthorAgent.__name__)
    assert restricted is not None
    report = {"path": RUN_REPORT_ROUTE.format(run_id=await seed_run(improver, agent_id=restricted.id))}
    (hidden,), _ = await chat(outsider, [("agentflow_get", report)])
    (shown,), _ = await chat(improver, [("agentflow_get", report)])
    assert json.loads(hidden)["agent_now"] is None
    assert json.loads(shown)["agent_now"] is not None


async def test_another_users_private_tool_is_refused_in_a_candidate_and_in_an_adopted_agent(improver):
    """Fails if a member can read or add another user's private tool to a candidate, or if adopting a candidate as a
    new agent gives that tool to an agent its creator did not create, as the agent update path refuses it; or if the
    tool's creator cannot adopt the candidate with their own tool."""
    db = await get_database()
    owner, outsider = member(improver, "owner"), member(improver, "outsider")
    tool = await private_tool(owner)
    agent_id = await evaluated_agent(owner, tools=(tool.name,))
    run_id = (await launch_and_execute(owner, agent_id, {"model_id": MODEL, "reasoning": HIGH}, 1))["run_id"]
    candidate = {"model_id": MODEL, "reasoning": LOW, "overrides": {"tools": {"add": [str(tool.id)]}}}

    (read, launched), asked = await chat(
        outsider,
        [
            ("agentflow_get", {"path": f"{API_PREFIX}/tools/{tool.id}"}),
            (
                "launch_eval_run",
                {
                    "agent_id": await evaluated_agent(outsider),
                    "candidates": [candidate],
                    "max_cost_usd": "1",
                    "reason": REASON,
                    "question_set_ids": [await question_set(outsider, count=1)],
                },
            ),
        ],
    )
    assert asked == []
    assert "not_found" in read
    assert f"not found or unavailable: ['{tool.id}']" in launched
    adoption = {"run_id": run_id, "candidate_position": 1, "mode": "new_agent", "reason": REASON}
    (refused,), _ = await chat(improver, [("apply_configuration", {**adoption, "name": "Admin " + uuid4().hex[:8]})])
    assert "tool_private_to_creator" in refused and str(tool.id) in refused
    # The REST adoption creates an agent the caller owns from any run they can read: a member does not find a tool
    # they cannot see, and the agent writer refuses an admin's agent the creator's private tool.
    rest = {}
    for caller in (outsider, improver):
        async with authenticated_client(caller) as client:
            rest[caller.user_id] = await client.post(
                f"{API_PREFIX}/evals/runs/{run_id}/configurations/1/adopt", json={"name": "Rest " + uuid4().hex[:8]}
            )
    hidden, guarded = rest[outsider.user_id], rest[improver.user_id]
    assert (hidden.status_code, hidden.json()["code"]) == (404, "tool_not_found"), hidden.text
    assert (guarded.status_code, guarded.json()["code"]) == (409, "tool_private_to_creator"), guarded.text
    name = "Owned " + uuid4().hex[:8]
    (adopted,), _ = await chat(owner, [("apply_configuration", {**adoption, "name": name})])
    created = await AgentDefinitionStore(db).get_agent(json.loads(adopted)["agent"]["agent_id"])
    assert created.created_by_user_id == owner.user_id
    assert tool.name in await AgentAssignmentStore(db).get_agent_tool_configs(created.id)
