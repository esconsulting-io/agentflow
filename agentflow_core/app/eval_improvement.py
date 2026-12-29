"""The eval improver's operations: allowlisted in-process reads and the evaluation endpoints it may call.

Reads go through an inner application that serves only the allowlisted routes of the main one, with the invoking
user's principal standing in for the bearer token. Route-level validation, authorization and response models apply
unchanged, and the model never sees a credential.
"""

import asyncio
from contextvars import ContextVar
from decimal import Decimal
import json
import re
from typing import Any, NoReturn, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
import httpx
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from agentflow_core.agent_configuration_errors import AgentConfigurationConflict
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import evals
from agentflow_core.app.endpoints.agent_assignment_routes import load_configurable_agent, load_visible_agent_config
from agentflow_core.app.endpoints.agent_lab_source_changes import compare_source_change, roll_back_change
from agentflow_core.app.endpoints.agents import tenant_model_policy
from agentflow_core.app.endpoints.eval_calibration import save_review_set
from agentflow_core.app.endpoints.eval_run_responses import (
    EvaluationRunCandidateResponse,
    EvaluationRunResponse,
    run_candidate_responses,
)
from agentflow_core.app.endpoints.evaluation_configurations import (
    adopt_run_candidate,
    apply_run_candidate_to_source,
    check_run_candidate_adoption,
    check_run_candidate_apply,
)
from agentflow_core.app.eval_approval_cards import (
    candidate_changes,
    candidate_comparison,
    candidate_results,
    rollback_changes,
)
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.catalog.agent_definition_store import require_agent_name_available
from agentflow_core.catalog.agent_resource_tool_requirements import PrivateToolAssignmentError
from agentflow_core.catalog.evaluation_config_integrity import (
    AgentInUse,
    EvaluationConfigurationConflict,
    agent_in_use,
    require_person_editable_configuration,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.improvement import (
    ApplyMode,
    QueryValue,
    question_set_names,
    register_eval_improvement_runtime,
    run_untrusted_label,
    setup_in_use,
)
from agentflow_core.evals.judge_contract import EVALUATION_JUDGE_AGENT_ID
from agentflow_core.evals.judge_reviews import includes_holdout, reserved_sets
from agentflow_core.evals.run_models import EvaluationRunReport
from agentflow_core.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationRunCreateRequest
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY, AuthenticatedPrincipal
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import ReasoningConfig, reasoning_in_use
from agentflow_core.models.approval_models import RequiredApproval
from agentflow_core.models.candidate_config_overrides import EvaluationCandidateOverrides
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.tools.execution_safety import conversation_untrusted_sources

API_PREFIX = "/api/v1"
# GET routes the improver may read: evaluations, their conversations, agent configuration and the catalogs it can add
# from. Credential-bearing routes (LLM provider config, connections, keys, exports, attachments) are deliberately
# absent; tool reads reach the improver with locked argument names only (``_LOCKED_VALUE_ROUTE``).
READ_ROUTES: tuple[str, ...] = (
    "/evals",
    "/evals/monthly-budget",
    "/evals/environments",
    "/evals/question-sets",
    "/evals/question-sets/page",
    "/evals/question-sets/{question_set_id}",
    "/evals/runs",
    "/evals/runs/page",
    "/evals/runs/{run_id}",
    "/evals/runs/{run_id}/report",
    "/evals/runs/{run_id}/judge-reviews",
    "/evals/runs/{run_id}/judge-calibration",
    "/conversations/{conversation_id}",
    "/conversations/{conversation_id}/info",
    "/conversations/{conversation_id}/messages",
    "/conversations/{conversation_id}/timeline",
    "/conversations/{conversation_id}/trace",
    "/conversations/{conversation_id}/runs",
    "/conversations/{conversation_id}/runs/{run_id}",
    "/conversations/{conversation_id}/calls/{call_id}/request-snapshot",
    "/conversations/{conversation_id}/context-usage/{call_id}",
    "/agents",
    "/agents/{agent_id}",
    "/agents/{agent_id}/context",
    "/agents/{agent_id}/manifest",
    "/agents/{agent_id}/versions",
    "/agents/{agent_id}/versions/{revision}",
    "/agents/{agent_id}/versions/{revision}/comparison",
    "/agents/{agent_id}/sub-agents",
    "/agents/{agent_id}/tools",
    "/agents/{agent_id}/skills",
    "/agents/{agent_id}/prompt-blocks",
    "/agents/{agent_id}/knowledge-bases",
    "/agents/{agent_id}/artifact-types",
    "/agents/{agent_id}/guardrails",
    "/prompt-blocks",
    "/prompt-blocks/{prompt_block_id}",
    "/prompt-blocks/{prompt_block_id}/versions",
    "/prompt-blocks/{prompt_block_id}/versions/{revision}",
    "/prompt-blocks/{prompt_block_id}/versions/{revision}/comparison",
    "/tools/{tool_id}",
    "/artifact-types/{artifact_type_id}",
    "/skills",
    "/skills/{skill_id}",
    "/skills/{skill_id}/files/{file_path:path}",
    "/skills/{skill_id}/versions",
    "/skills/{skill_id}/versions/{revision}",
    "/models",
)
_PRINCIPAL_DEPENDENCIES = (get_current_principal, get_current_user)
# Tool reads whose admin view carries workspace-locked argument values, which no agent or user of its runs sees.
_LOCKED_VALUE_ROUTE = re.compile(f"{API_PREFIX}/(tools/[^/]+|agents/[^/]+/tools)")
RUN_REPORT_ROUTE = f"{API_PREFIX}/evals/runs/{{run_id}}/report"
BASELINE_CANDIDATE_POSITION = 0


_caller: ContextVar[AuthenticatedPrincipal] = ContextVar("eval_improvement_caller")


async def _bound_principal() -> AuthenticatedPrincipal:
    return _caller.get()


def _authenticates(dependant: Dependant) -> bool:
    return any(
        dependency.call in _PRINCIPAL_DEPENDENCIES or _authenticates(dependency)
        for dependency in dependant.dependencies
    )


def _tool_error(exc: StarletteHTTPException) -> ToolError:
    if isinstance(exc, ApiError):
        return ToolError(
            redact_text(exc.message),
            error_type=exc.code,
            details={"status": exc.status_code, **cast(dict[str, JsonValue], redact_value(exc.details or {}))},
        )
    return ToolError(
        redact_text(str(exc.detail)), error_type=f"HTTP_{exc.status_code}", details={"status": exc.status_code}
    )


async def _refuse(request: Request, exc: Exception) -> NoReturn:  # noqa: ARG001
    """Turn a route's refusal into the tool error the improver reads."""
    if isinstance(exc, StarletteHTTPException):
        raise _tool_error(exc) from exc
    assert isinstance(exc, RequestValidationError), "Registered for route refusals only"
    raise ToolError(
        "The request does not match the route's parameters.",
        error_type="VALIDATION_ERROR",
        details={"status": 422, "errors": cast(JsonValue, jsonable_encoder(exc.errors()))},
    ) from exc


async def _not_readable(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
    raise ToolError(
        f"{scope['path']} is not a readable route. Readable routes are listed in your instructions.",
        error_type="NOT_ALLOWED",
    )


def _summary(detail: EvaluationRunResponse) -> dict[str, JsonValue]:
    return {
        "is_holdout": detail.is_holdout,
        "baseline_position": detail.source_evaluation.baseline_candidate_position if detail.source_evaluation else 0,
        "trial_summary": detail.trial_summary.model_dump(mode="json") if detail.trial_summary else None,
        "repetition_summary": detail.repetition_summary.model_dump(mode="json", exclude={"questions"})
        if detail.repetition_summary
        else None,
    }


_INDIVIDUAL_SCORE_FIELDS = frozenset(
    {
        "planned_attempts",
        "eligible_attempts",
        "scored_attempts",
        "passed_attempts",
        "failed_attempts",
        "conditional_accuracy",
        "planned_task_success",
        "scoring_coverage",
    }
)


def _direction(metric: dict[str, Any], baseline: dict[str, Any]) -> str | None:
    if metric["status"] != "available" or baseline["status"] != "available":
        return None
    value, reference = metric["value"], baseline["value"]
    if value is None or reference is None:
        return None
    return "higher" if value > reference else "lower" if value < reference else "equal"


def _comparison_report(report: dict[str, Any]) -> dict[str, JsonValue]:
    """Use the chat table's matched slots for comparisons. Keep coverage and errors separate."""
    candidates = report["candidates"]
    if len(candidates) <= 1:
        return report
    # Ledger coverage counts both candidate and scorer calls, not question attempts.
    report = report.copy()
    for key in ("total_cost", "total_execution_time"):
        report[key] = {field: report[key][field] for field in ("value", "unit", "status")}
    if not candidates[0]["matched"]["scored"]:
        # Individual failures cannot explain a comparison with no common observations.
        return {
            "run_id": report["run_id"],
            "status": report["status"],
            "total_cost": report["total_cost"],
            "comparison": "Unavailable. No shared scores. Execution or judge errors are not failed answers.",
            "candidates": [
                {
                    key: candidate[key]
                    for key in (
                        "candidate_position",
                        "model_id",
                        "reasoning_in_use",
                        "matched",
                        "execution_errors",
                        "judge_errors",
                    )
                }
                for candidate in candidates
            ],
        }
    position = report.get("baseline_position", 0)
    baseline = next(candidate for candidate in candidates if candidate["candidate_position"] == position)
    return {
        **report,
        "candidates": [
            {
                **{key: value for key, value in candidate.items() if key not in _INDIVIDUAL_SCORE_FIELDS},
                "is_baseline": candidate is baseline,
                "cost_per_attempt_vs_baseline": _direction(candidate["cost"], baseline["cost"]),
                "average_time_vs_baseline": _direction(candidate["latency"], baseline["latency"]),
            }
            for candidate in candidates
        ],
    }


async def _require_evaluation_conversation(request: Request) -> None:
    params = request.path_params
    conversation_id = params.get("conversation_id")
    if (conversation_id or params.get("run_id") or params.get("question_set_id")) and await includes_holdout(
        run_id=params.get("run_id"),
        sets=[params["question_set_id"]] if "question_set_id" in params else None,
        conversation=conversation_id,
    ):
        raise ToolError("Holdout data is excluded from improvement.", error_type="NOT_ALLOWED")
    if conversation_id is None:
        return
    conversation = await ConversationService.get_conversation(conversation_id)
    if (
        conversation is None
        or conversation.origin_type != EXPERIMENT_ORIGIN_TYPE
        or conversation.owner_user_id != EVALUATION_SERVICE_IDENTITY.user_id
    ):
        raise ToolError(
            f"Conversation {conversation_id} is not an evaluation conversation you can read.", error_type="NOT_ALLOWED"
        )


def _reads_app(routes: list[APIRoute]) -> FastAPI:
    """An application that serves ``routes`` only, to the principal bound for the call."""
    readable = APIRouter()
    readable.routes.extend(routes)
    reads = FastAPI(openapi_url=None, redirect_slashes=False, dependencies=[Depends(_require_evaluation_conversation)])
    reads.include_router(readable)
    reads.router.default = _not_readable
    reads.dependency_overrides.update(dict.fromkeys(_PRINCIPAL_DEPENDENCIES, _bound_principal))
    reads.add_exception_handler(StarletteHTTPException, _refuse)
    reads.add_exception_handler(RequestValidationError, _refuse)
    return reads


def _without_locked_values(tool: dict[str, Any]) -> dict[str, Any]:
    """A tool read with its locked arguments named and no value derived from them."""
    locked = tool.get("locked_arguments")
    if not isinstance(locked, dict):
        return tool
    lockable = tool["lockable_arguments"]
    assert isinstance(lockable, list), "A tool read lists its lockable arguments"
    return {
        **tool,
        "locked_arguments": sorted(locked),
        "lockable_arguments": [
            argument for argument in lockable if isinstance(argument, dict) and argument["name"] not in locked
        ],
    }


class ApplicationEvalImprovement:
    """The improver's operations bound to the running application."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._routes: list[APIRoute] | None = None
        self._reads: httpx.ASGITransport | None = None
        self._catalog: str | None = None

    def routes(self) -> list[APIRoute]:
        """The allowlisted GET routes; every one must exist and authenticate its caller."""
        if self._routes is None:
            wanted = {API_PREFIX + path for path in READ_ROUTES}
            routes = [
                route
                for route in self._app.routes
                if isinstance(route, APIRoute) and route.path in wanted and "GET" in route.methods
            ]
            missing = wanted - {route.path for route in routes}
            if missing:
                raise RuntimeError(f"Eval improver read routes are not mounted: {sorted(missing)}")
            unauthenticated = [route.path for route in routes if not _authenticates(route.dependant)]
            if unauthenticated:
                raise RuntimeError(f"Eval improver read routes must authenticate their caller: {unauthenticated}")
            self._routes = routes
        return self._routes

    async def get(self, path: str, query: dict[str, QueryValue], principal: AuthenticatedPrincipal) -> JsonValue:
        if not path.startswith(API_PREFIX + "/") or any(character in path for character in "?#%\\"):
            raise ToolError(
                f"path must be an exact {API_PREFIX}/... route path without a query string; pass query separately.",
                error_type="VALIDATION_ERROR",
            )
        if self._reads is None:
            self._reads = httpx.ASGITransport(app=_reads_app(self.routes()))
        request = httpx.Request("GET", f"http://agentflow.internal{path}", params=query)
        bound = _caller.set(principal)
        try:
            # The route runs in its own task so the context it binds (agent, tools, resources) stays out of the run.
            response = await asyncio.create_task(self._reads.handle_async_request(request))
            content = await response.aread()
        finally:
            _caller.reset(bound)
        if response.headers.get("content-type") != "application/json":
            raise ToolError(f"{path} does not return JSON.", error_type="UNSUPPORTED_RESPONSE")
        body: Any = json.loads(content)
        if request.url.path in (f"{API_PREFIX}/evals/question-sets", f"{API_PREFIX}/evals/question-sets/page"):
            hidden = await reserved_sets()
            key = "items" if "items" in body else "question_sets"
            body[key] = [item for item in body[key] if item["id"] not in hidden]
        if _LOCKED_VALUE_ROUTE.fullmatch(request.url.path):
            body = (
                [_without_locked_values(tool) for tool in body]
                if isinstance(body, list)
                else _without_locked_values(body)
            )
        trust = None
        if conversation := re.match(f"{API_PREFIX}/conversations/([^/]+)", request.url.path):
            sources = await conversation_untrusted_sources(conversation[1])
            trust = sources[0].content_trust if sources else None
        elif run := re.match(f"{API_PREFIX}/evals/runs/([^/]+)", request.url.path):
            trust = await run_untrusted_label(run[1])
            if request.url.path == RUN_REPORT_ROUTE.format(run_id=run[1]):
                try:
                    detail = await evals.get_evaluation_run(run[1], principal)
                except HTTPException as exc:
                    raise _tool_error(exc) from exc
                body = {**_summary(detail), "agent_now": await self._agent_now(detail, principal), **body}
                failed = {
                    (c["candidate_position"], f["question_id"]): f["reason"]
                    for c in body["candidates"]
                    for f in c["failures"]
                }
                body["remaining_failures"] = []
                for question in detail.questions:
                    latest = {}
                    for attempt in question.candidate_attempts:
                        pos = attempt.candidate_position
                        if (pos, question.id) in failed and (
                            pos not in latest or attempt.attempt_number > latest[pos].attempt_number
                        ):
                            latest[pos] = attempt
                    if latest:
                        body["remaining_failures"].append(
                            {
                                "question_id": question.id,
                                "turns": [turn.model_dump(mode="json") for turn in question.turns],
                                "answers": [
                                    {"position": pos, "answer": a.candidate_answer, "reason": failed[pos, question.id]}
                                    for pos, a in latest.items()
                                ],
                            }
                        )
        return body if trust is None else {"content_trust": trust, **body}

    async def _agent_now(
        self, run: EvaluationRunResponse, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue] | None:
        """Whether the baseline still matches the visible agent."""
        run_id = run.id
        baseline = run.candidates[BASELINE_CANDIDATE_POSITION]
        try:
            await load_visible_agent_config(baseline.agent_id, principal)
        except ApiError as exc:
            if exc.code in (ErrorCode.AGENT_NOT_FOUND, ErrorCode.AGENT_ADMIN_REQUIRED):
                return None
            raise
        current = await agent_in_use(baseline.agent_id, principal)
        return {
            **setup_in_use(current.model_id, current.reasoning),
            "is_baseline": _runs_as(current, baseline) and await _is_unedited(run_id, baseline.agent_id, principal),
        }

    def api_catalog(self) -> str:
        """One line per allowlisted GET route: path, its OpenAPI summary, then its query parameters."""
        if self._catalog is None:
            lines = []
            for route in self.routes():
                parameters = ", ".join(
                    parameter.alias + ("" if parameter.field_info.is_required() else "?")
                    for parameter in get_flat_dependant(route.dependant, skip_repeats=True).query_params
                )
                summary = route.summary or route.name.replace("_", " ").title()
                lines.append(f"{route.path_format} - {summary}" + (f" (query: {parameters})" if parameters else ""))
            self._catalog = "\n".join(lines)
        return self._catalog

    async def _agent_name(self, agent_id: str, principal: AuthenticatedPrincipal) -> JsonValue:
        if agent_id == EVALUATION_JUDGE_AGENT_ID:
            return (await load_configurable_agent(agent_id, principal)).name
        agent = await self.get(f"{API_PREFIX}/agents/{agent_id}", {}, principal)
        assert isinstance(agent, dict), "The agent read returns an object"
        return agent["display_name"]

    async def _check_launch(self, request: EvaluationRunCreateRequest, principal: AuthenticatedPrincipal) -> None:
        await load_configurable_agent(request.agent_id, principal)
        if request.use_current_question_sets:
            if (
                not request.source_run_id
                or not request.question_set_ids
                or not set(request.question_set_ids) <= await reserved_sets()
            ):
                raise ToolError("Validation requires a reserved holdout set.", error_type="NOT_ALLOWED")
            if not await includes_holdout(run_id=request.source_run_id):
                return
        elif not await includes_holdout(run_id=request.source_run_id, sets=request.question_set_ids):
            return
        raise ToolError("Holdout data is excluded from improvement.", error_type="NOT_ALLOWED")

    async def launch_preview(
        self, request: EvaluationRunCreateRequest, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue]:
        try:
            await self._check_launch(request, principal)
            preflight = await evals.evaluation_run_preflight(request, principal)
            source = (
                None
                if request.source_run_id is None
                else await evals.require_tenant_evaluation_run(request.source_run_id, principal)
            )
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        baseline, *candidates = request.candidates
        executions = preflight.candidate_slots // len(request.candidates)
        estimate = (
            None
            if source is None
            else _estimated_cost(
                (await EvaluationRunService.get_reports([source]))[source.id], request.candidates, executions
            )
        )
        if request.use_current_question_sets and estimate is not None:
            for limit in (preflight.shared_budget, preflight.user_budget):
                if limit is not None and estimate > limit.remaining_usd:
                    raise ToolError(
                        f"Validation is estimated at ${estimate} with ${limit.remaining_usd} available. "
                        "Keep the development results and report that validation needs more budget.",
                        error_type="BUDGET_LIMIT",
                    )
        question_set_ids = request.question_set_ids
        if question_set_ids is None:
            assert source is not None, "A run without question sets names its source run"
            question_set_ids = source.question_set_ids
        changes = await candidate_changes(
            request.agent_id,
            run_candidate_responses(source)[1:] if request.use_current_question_sets else candidates,
            await tenant_model_policy(principal),
        )
        return {
            "agent_name": await self._agent_name(request.agent_id, principal),
            "estimated_cost_usd": None if estimate is None else str(estimate),
            "question_count": executions // request.trials_per_question,
            "trials_per_question": request.trials_per_question,
            "source": None if source is None else {"run_id": source.id, "name": source.name},
            "question_set_names": await question_set_names(question_set_ids),
            "tools_with_effects": cast(JsonValue, preflight.tool_effects_to_acknowledge),
            "baseline": setup_in_use(baseline.model_id, baseline.reasoning),
            "candidates": [
                {
                    "label": candidate.label,
                    **setup_in_use(candidate.model_id, candidate.reasoning),
                    "changes": cast(JsonValue, changed),
                }
                for candidate, changed in zip(candidates, changes, strict=True)
            ],
        }

    async def launch_run(
        self, request: EvaluationRunCreateRequest, idempotency_key: str, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue]:
        try:
            await self._check_launch(request, principal)
            run_id = await evals.queue_evaluation_run(request, principal=principal, idempotency_key=idempotency_key)
            run = await evals.get_evaluation_run(run_id, principal)
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        if request.use_current_question_sets:
            return {
                "run_id": run.id,
                "status": run.status,
                "next_step": f"Call wait_for_eval_run(run_id='{run.id}') for aggregate validation results.",
            }
        baseline = run.candidates[BASELINE_CANDIDATE_POSITION]
        assert baseline.model_id is not None, "An evaluation candidate records its model"
        return {
            "run_id": run.id,
            "status": run.status,
            "next_step": "Call wait_for_eval_run with only this run_id. Review remaining_failures before concluding.",
            "question_count": len(run.questions) // run.trials_per_question,
            "trials_per_question": run.trials_per_question,
            "max_cost_usd": str(run.max_cost_usd) if run.max_cost_usd is not None else None,
            "judge": cast(JsonValue, run.judge.model_dump(mode="json")),
            "baseline": setup_in_use(baseline.model_id, baseline.reasoning),
            "candidates": cast(JsonValue, [candidate.model_dump(mode="json") for candidate in run.candidates]),
        }

    async def run_report(self, run_id: str, principal: AuthenticatedPrincipal) -> dict[str, JsonValue]:
        if await includes_holdout(run_id=run_id):
            try:
                detail = await evals.get_evaluation_run(run_id, principal)
                aggregate = await evals.get_evaluation_run_report(run_id, principal)
            except HTTPException as exc:
                raise _tool_error(exc) from exc
            # Holdout answers, failure reasons, overrides and per-question records never enter model context.
            report = {
                **_summary(detail),
                **aggregate.model_dump(
                    mode="json",
                    include={
                        "run_id": True,
                        "status": True,
                        "question_count": True,
                        "trials_per_question": True,
                        "total_cost": True,
                        "total_execution_time": True,
                        "planned_attempts": True,
                        "eligible_attempts": True,
                        "candidates": {
                            "__all__": {
                                "candidate_position",
                                "label",
                                "model_id",
                                "reasoning_in_use",
                                "matched",
                                "verdict_comparison",
                                *_INDIVIDUAL_SCORE_FIELDS,
                                "cost",
                                "latency",
                                "tokens",
                                "execution_errors",
                                "judge_errors",
                            }
                        },
                    },
                ),
            }
        else:
            report = await self.get(RUN_REPORT_ROUTE.format(run_id=run_id), {}, principal)
            assert isinstance(report, dict), "The report read returns an object"
        return _comparison_report(report)

    async def prepare_judge_evaluation(self, run_id: str, principal: AuthenticatedPrincipal) -> dict[str, JsonValue]:
        await self.require_changeable_run(run_id, principal)
        run = await evals.require_tenant_evaluation_run(run_id, principal, allow_skill_preview=False)
        if run.status != "completed":
            raise ToolError("Select a completed evaluation.", error_type="VALIDATION_ERROR")
        await load_configurable_agent(EVALUATION_JUDGE_AGENT_ID, principal)
        try:
            saved, examples = await save_review_set(run, principal, "development")
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        return {
            "agent_id": EVALUATION_JUDGE_AGENT_ID,
            "question_set_id": saved.id,
            "review_count": len(examples),
            "reviews": [
                {"input": r.content, "human_verdict": r.reference, "original_judge_verdict": r.original}
                for r in examples
            ],
        }

    async def require_changeable_run(self, run_id: str, principal: AuthenticatedPrincipal) -> None:
        if await includes_holdout(run_id=run_id):
            raise ToolError("Holdout data is excluded from improvement.", error_type="NOT_ALLOWED")
        await self.require_report_access(run_id, principal)

    async def require_report_access(self, run_id: str, principal: AuthenticatedPrincipal) -> None:
        try:
            run = await evals.get_evaluation_run(run_id, principal)
            for agent_id in dict.fromkeys(candidate.agent_id for candidate in run.candidates):
                await load_configurable_agent(agent_id, principal)
        except HTTPException as exc:
            raise _tool_error(exc) from exc

    async def apply_approval(
        self,
        run_id: str,
        candidate_position: int,
        *,
        mode: ApplyMode,
        name: str | None,
        reason: str,
        conversation_id: str,
        principal: AuthenticatedPrincipal,
    ) -> RequiredApproval:
        await self.require_changeable_run(run_id, principal)
        try:
            run = await evals.get_evaluation_run(run_id, principal)
            configurations = {candidate.candidate_position: candidate for candidate in run.candidates}
            if candidate_position not in configurations:
                raise ToolError(
                    f"Run {run_id} has no candidate at position {candidate_position}.", error_type="NOT_FOUND"
                )
            candidate = configurations[candidate_position]
            if mode == "new_agent":
                if name is None:
                    raise ToolError(
                        "Adopting a configuration as a new agent requires name.", error_type="VALIDATION_ERROR"
                    )
                await check_run_candidate_adoption(run_id, candidate_position, principal=principal)
                await _require_free_name(name)
            current = await agent_in_use(candidate.agent_id, principal)
            if mode == "in_place":
                _require_compared_with(current, configurations[BASELINE_CANDIDATE_POSITION])
                await check_run_candidate_apply(
                    run_id, candidate_position, expected_revision=current.revision, principal=principal
                )
            report = await evals.get_evaluation_run_report(run_id, principal)
            record = await evals.require_tenant_evaluation_run(run_id, principal)
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        assert candidate.model_id is not None, "An evaluation candidate records its model"
        results = {scored.candidate_position: candidate_results(scored) for scored in report.candidates}
        comparison = await candidate_comparison(
            record, report, candidate_position, BASELINE_CANDIDATE_POSITION, conversation_id
        )
        (changes,) = await candidate_changes(candidate.agent_id, [candidate], await tenant_model_policy(principal))
        return RequiredApproval(
            preview={
                "kind": "evaluation_apply",
                "reason": reason,
                "mode": mode,
                "agent_name": await self._agent_name(candidate.agent_id, principal),
                "new_agent_name": name if mode == "new_agent" else None,
                "run": {"run_id": run_id, "name": run.name, "status": run.status},
                "candidate": {"label": candidate.label, **setup_in_use(candidate.model_id, candidate.reasoning)},
                "changes": changes,
                "results": {
                    "baseline": results[BASELINE_CANDIDATE_POSITION],
                    "candidate": results[candidate_position],
                },
                "comparison": comparison,
            },
            server_evidence={"expected_revision": current.revision},
        )

    async def adopt_as_new_agent(
        self,
        run_id: str,
        candidate_position: int,
        *,
        name: str,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        try:
            agent = await adopt_run_candidate(
                run_id, candidate_position, name=name, description=None, principal=principal
            )
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        except PrivateToolAssignmentError as exc:
            refusal = ApiError(409, ErrorCode.TOOL_PRIVATE_TO_CREATOR, str(exc), {"tool_ids": list(exc.tool_ids)})
            raise _tool_error(refusal) from exc
        return {"mode": "new_agent", "agent": cast(JsonValue, agent.model_dump(mode="json"))}

    async def apply_in_place(
        self,
        run_id: str,
        candidate_position: int,
        *,
        expected_revision: int,
        request_id: UUID,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        try:
            run = await evals.get_evaluation_run(run_id, principal)
            baseline = next(c for c in run.candidates if c.candidate_position == BASELINE_CANDIDATE_POSITION)
            current = await agent_in_use(baseline.agent_id, principal)
            # At a later revision the apply itself replays this request's receipt or refuses.
            if current.revision == expected_revision:
                _require_compared_with(current, baseline)
            agent = await apply_run_candidate_to_source(
                run_id,
                candidate_position,
                expected_revision=expected_revision,
                request_id=request_id,
                principal=principal,
            )
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        return {"mode": "in_place", "agent": cast(JsonValue, agent.model_dump(mode="json"))}

    async def rollback_approval(
        self, agent_id: str, change_id: str, principal: AuthenticatedPrincipal
    ) -> RequiredApproval:
        try:
            comparison = await compare_source_change(agent_id, change_id, principal)
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        if comparison.receipt.rolled_back_at is not None:
            raise ToolError("This change was already rolled back.", error_type="CONFLICT")
        if not comparison.can_rollback:
            raise ToolError(
                "The agent changed after this configuration was applied, so it can no longer be rolled back.",
                error_type="CONFLICT",
            )
        return RequiredApproval(
            preview={
                "kind": "evaluation_configuration_rollback",
                "agent_name": await self._agent_name(agent_id, principal),
                "applied_at": comparison.receipt.created_at.isoformat(),
                "changes": await rollback_changes(
                    agent_id, comparison.before, comparison.after, await tenant_model_policy(principal)
                ),
            },
            server_evidence={"expected_revision": comparison.current_revision},
        )

    async def roll_back(
        self,
        agent_id: str,
        change_id: str,
        *,
        expected_revision: int,
        request_id: UUID,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        try:
            receipt = await roll_back_change(
                agent_id, change_id, request_id=request_id, expected_revision=expected_revision, principal=principal
            )
        except HTTPException as exc:
            raise _tool_error(exc) from exc
        return cast(dict[str, JsonValue], receipt.model_dump(mode="json"))


def _estimated_cost(
    source: EvaluationRunReport, candidates: list[EvaluationCandidateCreateRequest], executions: int
) -> Decimal | None:
    """Expected spend from the source run's settled costs; see ``EvalImprovementRuntime.launch_preview``."""
    measured = [
        (setup_in_use(run.model_id, run.reasoning), Decimal(str(run.cost.numerator)), run.cost.denominator)
        for run in source.candidates
        if run.model_id is not None and run.cost.numerator is not None and run.cost.denominator
    ]
    if not measured or source.total_cost.numerator is None:
        return None
    spend = sum((usd for _, usd, _ in measured), Decimal(0))
    judging = (Decimal(str(source.total_cost.numerator)) - spend) / sum(count for _, _, count in measured)
    total = Decimal(0)
    for candidate in candidates:
        setup = setup_in_use(candidate.model_id, candidate.reasoning)
        runs = [(usd, count) for measured_setup, usd, count in measured if measured_setup == setup]
        if not runs:
            return None
        per_execution = sum((usd for usd, _ in runs), Decimal(0)) / sum(count for _, count in runs)
        total += (per_execution + judging) * executions
    return total.quantize(Decimal("0.01"))


def _described(model_id: str, reasoning: ReasoningConfig) -> str:
    spec = get_model_spec(model_id)
    in_use = reasoning_in_use(reasoning, model_id)
    return f"{model_id if spec is None else spec.name} at {in_use.effort or in_use.mode} reasoning"


def _runs_as(current: AgentInUse, baseline: EvaluationRunCandidateResponse) -> bool:
    """Whether a run's baseline ran the model and reasoning the agent's chats run on now, and nothing over them."""
    return (
        baseline.model_id is not None
        and setup_in_use(baseline.model_id, baseline.reasoning) == setup_in_use(current.model_id, current.reasoning)
        and baseline.overrides in (None, EvaluationCandidateOverrides())
    )


async def _require_free_name(name: str, session: AsyncSession | None = None) -> None:
    try:
        async with tenant_session_scope(session) as scoped:
            await require_agent_name_available(scoped, name=name)
    except AgentConfigurationConflict as exc:
        raise ToolError(str(exc), error_type="CONFLICT") from exc


async def _is_unedited(run_id: str, agent_id: str, principal: AuthenticatedPrincipal) -> bool:
    """Whether nothing a person can edit on the agent changed since the run saved its setup."""
    configuration = await EvaluationRunService.get_agent_configuration(run_id=run_id)
    if configuration is None:
        return False
    try:
        await require_person_editable_configuration(agent_id, principal.user_id, configuration["definition"])
    except EvaluationConfigurationConflict:
        return False
    return True


def _require_compared_with(current: AgentInUse, baseline: EvaluationRunCandidateResponse) -> None:
    """Refuse a run whose baseline is not on the setup the agent's chats run on now."""
    if _runs_as(current, baseline):
        return
    assert baseline.model_id is not None, "An evaluation candidate records its model"
    compared = _described(baseline.model_id, baseline.reasoning)
    raise ToolError(
        f"This run compared against {compared}{'' if baseline.overrides is None else ' with configuration overrides'}, "
        f"but the agent now runs {_described(current.model_id, current.reasoning)}. Call launch_eval_run with this "
        "configuration to compare them.",
        error_type="CONFLICT",
    )


def register_eval_improvement(app: FastAPI) -> None:
    register_eval_improvement_runtime(ApplicationEvalImprovement(app))
