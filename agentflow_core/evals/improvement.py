"""Application-owned evaluation operations exposed to the eval improver only.

The application registers its implementation at startup. Every operation runs in process as the invoking user, so
the endpoint owners' authorization, validation and cost admission apply unchanged and the model never holds a
credential.
"""

from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import CTE, Select, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.admission_retry import retrying_database_admission
from agentflow_core.database.connection import get_current_tenant, tenant_session_scope
from agentflow_core.database.conversation_spend import conversation_spend_select
from agentflow_core.database.migration_models import (
    ConversationPart,
    ConversationUntrustedContent,
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationRequestReceipt,
    EvaluationRun,
)
from agentflow_core.evals.run_requests import EvaluationRunCreateRequest
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.authorization import principal_can_author_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.reasoning import ReasoningConfig, reasoning_in_use
from agentflow_core.models.approval_models import RequiredApproval
from agentflow_core.utils.startup_slot import StartupSlot

QueryValue = str | int | bool | list[str]
LaunchAdmission = Literal["auto", "asked"]
ApplyMode = Literal["new_agent", "in_place"]
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})
LAUNCH_TOOL_NAME = "launch_eval_run"


def setup_in_use(model_id: str, reasoning: ReasoningConfig) -> dict[str, JsonValue]:
    """A model and its reasoning as the user and the improver read them, the reasoning named by effort."""
    return {
        "model_id": model_id,
        "reasoning": reasoning_in_use(reasoning, model_id).model_dump(mode="json", exclude_none=True),
    }


class EvalImprovementRuntime(Protocol):
    async def get(self, path: str, query: dict[str, QueryValue], principal: AuthenticatedPrincipal) -> JsonValue:
        """The JSON body an allowlisted GET route returns to ``principal``.

        A run report also carries ``agent_now``: the model and reasoning the evaluated agent's chats run on now and
        whether the run's baseline is that agent as it is now (``is_baseline``), or None once the agent is deleted or
        when ``principal`` cannot see it. A conversation that read untrusted content, and every read of a run with such
        a conversation, carries that content's ``content_trust`` label."""
        ...

    def api_catalog(self) -> str:
        """One line per allowlisted GET route: path, summary and parameters."""
        ...

    async def launch_preview(
        self, request: EvaluationRunCreateRequest, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue]:
        """Make every check queueing ``request`` would make, without queueing it, and refuse an agent ``principal``
        may not change; raise ToolError on failure.

        Returns what the run tests, as its approval card shows it. ``estimated_cost_usd`` prices each candidate at
        the source run's mean settled cost per execution, judging included, of the same model and reasoning; None
        when the source run has no such measurement."""
        ...

    async def launch_run(
        self, request: EvaluationRunCreateRequest, idempotency_key: str, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue]:
        """Queue an evaluation run of an agent ``principal`` may change, as ``principal``; returns its id, status,
        baseline and candidates."""
        ...

    async def run_report(self, run_id: str, principal: AuthenticatedPrincipal) -> dict[str, JsonValue]:
        """Report matched scores for comparisons and only aggregate results for holdouts."""
        ...

    async def prepare_judge_evaluation(
        self, run_id: str, principal: AuthenticatedPrincipal
    ) -> dict[str, JsonValue]: ...

    async def require_report_access(self, run_id: str, principal: AuthenticatedPrincipal) -> None:
        """Refuse a run ``principal`` cannot read, or whose evaluated agent ``principal`` may not change."""
        ...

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
        """Make the checks applying a run candidate would make, without changing anything; raise ToolError on failure.

        The card shows the candidate, its changes from the live agent, its results beside the baseline's and their
        comparison from the run's report: cost and time multiples, questions and trials, and its results on the
        questions the improver in ``conversation_id`` could not have tuned it on. The evidence fixes the agent
        revision the user approves replacing."""
        ...

    async def adopt_as_new_agent(
        self,
        run_id: str,
        candidate_position: int,
        *,
        name: str,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        """Create a new agent with a completed run candidate's configuration."""
        ...

    async def apply_in_place(
        self,
        run_id: str,
        candidate_position: int,
        *,
        expected_revision: int,
        request_id: UUID,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        """Apply a run candidate to the evaluated agent against its baseline (position 0), with a rollback receipt."""
        ...

    async def rollback_approval(
        self, agent_id: str, change_id: str, principal: AuthenticatedPrincipal
    ) -> RequiredApproval:
        """Make the checks undoing an in-place apply would make, without changing anything; raise ToolError on failure.

        The card shows what the agent gets back; the evidence fixes the agent revision the rollback replaces."""
        ...

    async def roll_back(
        self,
        agent_id: str,
        change_id: str,
        *,
        expected_revision: int,
        request_id: UUID,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, JsonValue]:
        """Restore the configuration an in-place apply replaced; returns the change's updated receipt."""
        ...


eval_improvement_runtime_slot: StartupSlot[EvalImprovementRuntime] = StartupSlot(
    missing="The application has not registered eval improvement."
)


def register_eval_improvement_runtime(runtime: EvalImprovementRuntime) -> None:
    """Bind the API application's evaluation operations at startup."""
    eval_improvement_runtime_slot.set(runtime)


def eval_improvement_context() -> tuple[EvalImprovementRuntime, AuthenticatedPrincipal]:
    """The registered runtime and the invoking user, who may create agents; refuses every other caller.

    Each operation then acts with that user's permissions: it changes only agents the user may change."""
    principal = get_auth_principal()
    if not principal_can_author_agent_resources(principal) or principal is None:
        raise ToolError("Eval improvement requires a signed-in user.", error_type="FORBIDDEN")
    if principal.principal_kind != "human":
        raise ToolError("Eval improvement requires a user principal.", error_type="FORBIDDEN")
    if principal.tenant_name != get_current_tenant():
        raise ToolError("Eval improvement requires the authenticated tenant context.", error_type="FORBIDDEN")
    runtime = eval_improvement_runtime_slot.value
    if runtime is None:
        raise ToolError("The application has not registered eval improvement.", error_type="UNAVAILABLE")
    return runtime, principal


def launch_key_prefix(conversation_id: str) -> str:
    """The prefix of the evaluation request key of every launch from one conversation."""
    return f"eval-improver:{conversation_id}:"


def launch_idempotency_key(conversation_id: str, admission: LaunchAdmission, call_key: str) -> str:
    """The evaluation request key of one launch call; its prefix ties a launch to its conversation and admission."""
    return f"{launch_key_prefix(conversation_id)}{admission}:{call_key}"


def _run_conversations(run_ids: Select[tuple[str]]) -> CTE:
    """The conversation of every candidate and judge attempt of these runs."""
    candidates = (
        select(EvaluationQuestion.run_id, EvaluationCandidateAttempt.conversation_id)
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids))
    )
    judges = (
        select(EvaluationQuestion.run_id, EvaluationJudgeAttempt.conversation_id)
        .join(EvaluationCandidateAttempt, EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id)
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids))
    )
    return union_all(candidates, judges).cte("run_conversations")


async def run_untrusted_label(run_id: str, session: AsyncSession | None = None) -> str | None:
    """The newest untrusted content label of the run's conversations, or None when none read untrusted content."""
    conversations = _run_conversations(select(EvaluationRun.id).where(EvaluationRun.id == run_id))
    async with tenant_session_scope(session) as scoped:
        return await scoped.scalar(
            select(ConversationUntrustedContent.content_trust)
            .where(ConversationUntrustedContent.conversation_id.in_(select(conversations.c.conversation_id)))
            .order_by(ConversationUntrustedContent.last_seen_at.desc())
            .limit(1)
        )


async def auto_launch_spend(
    principal: AuthenticatedPrincipal, conversation_id: str, call_key: str, session: AsyncSession | None = None
) -> Decimal:
    """What the runs this user launched unasked from the conversation count for, other than the given call's: each
    run's cost cap, or its settled spend once that is larger."""
    launched = (
        select(EvaluationRun.id, EvaluationRun.max_cost_usd)
        .join(EvaluationRequestReceipt, EvaluationRequestReceipt.run_id == EvaluationRun.id)
        .where(
            EvaluationRequestReceipt.owner_user_id == principal.user_id,
            EvaluationRequestReceipt.idempotency_key.startswith(
                launch_idempotency_key(conversation_id, "auto", ""), autoescape=True
            ),
            EvaluationRequestReceipt.idempotency_key != launch_idempotency_key(conversation_id, "auto", call_key),
        )
        .cte("launched_runs")
    )
    attempts = _run_conversations(select(launched.c.id))
    ledger = conversation_spend_select(select(attempts.c.conversation_id)).cte("launched_ledger")
    counted = (
        select(func.greatest(launched.c.max_cost_usd, func.sum(ledger.c.settled_usd)).label("usd"))
        .select_from(launched)
        .outerjoin(attempts, attempts.c.run_id == launched.c.id)
        .outerjoin(ledger, ledger.c.conversation_id == attempts.c.conversation_id)
        .group_by(launched.c.id, launched.c.max_cost_usd)
        .subquery()
    )
    async with tenant_session_scope(session) as scoped:
        return Decimal((await scoped.execute(select(func.coalesce(func.sum(counted.c.usd), 0)))).scalar_one())


async def question_set_names(question_set_ids: list[str], session: AsyncSession | None = None) -> list[JsonValue]:
    """The names of the question sets that still exist, in name order."""
    async with tenant_session_scope(session) as scoped:
        names = await scoped.scalars(
            select(EvaluationQuestionSet.name)
            .where(EvaluationQuestionSet.id.in_(question_set_ids))
            .order_by(EvaluationQuestionSet.name)
        )
        return list(names)


@retrying_database_admission("evaluation_run")
async def run_progress(run_id: str, session: AsyncSession | None = None) -> dict[str, JsonValue]:
    """A run's status and its candidate attempt counts by status, from two narrow reads."""
    async with tenant_session_scope(session) as scoped:
        status = (await scoped.execute(select(EvaluationRun.status).where(EvaluationRun.id == run_id))).scalar()
        if status is None:
            raise ToolError(f"Evaluation run {run_id} was not found.", error_type="NOT_FOUND")
        counts = await scoped.execute(
            select(EvaluationCandidateAttempt.status, func.count())
            .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
            .where(EvaluationQuestion.run_id == run_id)
            .group_by(EvaluationCandidateAttempt.status)
        )
    return {"status": status, "attempts": dict(counts.tuples().all())}


async def require_inspection(
    conversation_id: str, request: EvaluationRunCreateRequest, root_call_id: str | None
) -> None:
    """Only a successful read of this target and source in this chat qualifies, including after a follow-up."""
    result = ConversationPart.output_data
    if root_call_id:
        async with tenant_session_scope(None) as session:
            incomplete = await session.scalar(
                select(result["report"]["run_id"].astext)
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.root_call_id == root_call_id,
                    ConversationPart.part_type == "tool_response",
                    ConversationPart.tool_name == "wait_for_eval_run",
                    ConversationPart.status == "completed",
                    ConversationPart.replaced_at.is_(None),
                    result["complete"].as_boolean().is_(False),
                )
                .limit(1)
            )
        if incomplete:
            raise ToolError(
                f"Comparison {incomplete} is incomplete. Stop and report missing coverage. "
                "Do not repeat paid work or replay on holdout.",
                error_type="INCOMPLETE_COMPARISON",
            )
    if request.use_current_question_sets:
        async with tenant_session_scope(None) as session:
            completed = await session.scalar(
                select(ConversationPart.status)
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.part_type == "tool_response",
                    ConversationPart.tool_name == "wait_for_eval_run",
                    ConversationPart.status == "completed",
                    ConversationPart.replaced_at.is_(None),
                    select(EvaluationRequestReceipt.run_id)
                    .where(
                        EvaluationRequestReceipt.run_id == request.source_run_id,
                        EvaluationRequestReceipt.idempotency_key.startswith(
                            launch_key_prefix(conversation_id), autoescape=True
                        ),
                    )
                    .exists(),
                    result["report"]["run_id"].astext == request.source_run_id,
                    result["report"]["status"].astext == "completed",
                )
                .limit(1)
            )
        if not completed:
            raise ToolError(
                "Launch development in this chat and read its results with wait_for_eval_run before validation.",
                error_type="VALIDATION_ERROR",
            )
        return
    field = "source_run_id" if request.source_run_id else "question_set_id"
    needed = {request.source_run_id} if request.source_run_id else set(request.question_set_ids or ())
    source = result[field].astext
    async with tenant_session_scope(None) as session:
        inspected = await session.scalars(
            select(source)
            .distinct()
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.part_type == "tool_response",
                ConversationPart.tool_name == "inspect_evaluation",
                ConversationPart.status == "completed",
                ConversationPart.replaced_at.is_(None),
                result["agent_id"].astext == request.agent_id,
                source.in_(needed),
            )
        )
    if missing := needed.difference(inspected):
        raise ToolError(
            f"Before launching, call inspect_evaluation with agent_id={request.agent_id} and {field} for each of "
            f"{sorted(missing)}. Use the returned evidence to choose candidates.",
            error_type="VALIDATION_ERROR",
        )
