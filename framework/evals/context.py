"""Request-scoped eval environment state and business-egress guard."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Iterator, Literal

from framework.exceptions import ToolError
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentError,
    eval_environment_registry,
)

EVAL_ATTEMPT_HEADER = "X-AgentFlow-Eval-Attempt"
EVAL_LEASE_HEADER = "X-AgentFlow-Eval-Lease"
EVAL_GENERATION_HEADER = "X-AgentFlow-Eval-Generation"

if TYPE_CHECKING:
    from framework.models.skill_preview import SkillPreviewDefinition


@dataclass(frozen=True, slots=True, kw_only=True)
class EvalChatContext:
    """Trusted evaluation inputs supplied by experiment and internal dispatchers."""

    experiment_id: str | None = None
    environment: str | None = None
    tool_mocks: list[dict[str, Any]] | None = None
    tool_effects_mode: Literal["live", "isolated"] | None = None
    guardrails_enabled: bool | None = None
    skill_preview: SkillPreviewDefinition | None = None
    private_draft_id: str | None = None
    private_draft_conversation_id: str | None = None

    def __post_init__(self) -> None:
        if self.tool_effects_mode not in {None, "live", "isolated"}:
            raise ValueError("Invalid evaluation tool effects mode")
        if self.private_draft_id is not None and (
            not self.experiment_id
            or not self.private_draft_id
            or self.private_draft_id != self.private_draft_id.strip()
        ):
            raise ValueError("Private draft evaluations require an exact draft and evaluation run")
        if self.skill_preview is not None:
            from framework.models.skill_preview import SkillPreviewDefinition

            if not isinstance(self.skill_preview, SkillPreviewDefinition) or not self.experiment_id:
                raise ValueError("Skill previews require a typed source and an evaluation run")
            if self.private_draft_id is not None and self.private_draft_id != self.skill_preview.draft_id:
                raise ValueError("The private evaluation belongs to a different draft")
        if self.skill_preview_draft_id is not None and not self.private_draft_conversation_id:
            raise ValueError("Private draft evaluations require their source conversation")

    @property
    def skill_preview_draft_id(self) -> str | None:
        return self.skill_preview.draft_id if self.skill_preview is not None else self.private_draft_id

    @property
    def effective_guardrails(self) -> bool | None:
        if self.guardrails_enabled is None and self.environment is not None:
            return False
        return self.guardrails_enabled


@dataclass(frozen=True, slots=True)
class EvalEnvironmentAttemptBinding:
    request: EvalEnvironmentAttemptRequest
    resources: EvalEnvironmentAttemptResources


_active_eval_attempt: ContextVar[EvalEnvironmentAttemptBinding | None] = ContextVar("active_eval_attempt", default=None)
_verified_metadata_egress: ContextVar[tuple[EvalEnvironmentAttemptBinding, str, str] | None] = ContextVar(
    "verified_eval_metadata_egress", default=None
)


def active_eval_attempt() -> EvalEnvironmentAttemptBinding | None:
    return _active_eval_attempt.get()


@contextmanager
def eval_attempt_binding_scope(binding: EvalEnvironmentAttemptBinding | None) -> Iterator[None]:
    token = _active_eval_attempt.set(binding)
    try:
        yield
    finally:
        _active_eval_attempt.reset(token)


_active_eval_environment: ContextVar[str | None] = ContextVar("active_eval_environment", default=None)
_active_prompt_eval_environment: ContextVar[str | None] = ContextVar("active_prompt_eval_environment", default=None)
_evaluation_prompt_active: ContextVar[bool] = ContextVar("evaluation_prompt_active", default=False)
_active_eval_tool_catalog: ContextVar[str | None] = ContextVar("active_eval_tool_catalog", default=None)
_active_live_tool: ContextVar[str | None] = ContextVar("active_eval_live_tool", default=None)
_active_eval_guardrails_enabled: ContextVar[bool | None] = ContextVar("active_eval_guardrails_enabled", default=None)


def active_eval_environment() -> str | None:
    return _active_eval_environment.get()


def active_prompt_eval_environment() -> str | None:
    """Eval environment whose discovery catalogs should be rendered into the prompt."""
    return _active_prompt_eval_environment.get()


def evaluation_prompt_active() -> bool:
    """Whether prompt preparation belongs to an evaluation candidate or judge."""
    return _evaluation_prompt_active.get()


def active_eval_tool_catalog() -> str | None:
    """Eval environment whose mocked tools are being added to an agent catalog."""
    return _active_eval_tool_catalog.get()


def active_live_tool() -> str | None:
    """Real tool currently executing inside an eval environment."""
    return _active_live_tool.get()


def eval_guardrails_enabled() -> bool | None:
    """Return eval guardrail enablement when an eval environment is active."""
    return _active_eval_guardrails_enabled.get()


@contextmanager
def eval_environment_tool_catalog_scope(eval_environment: str | None) -> Iterator[None]:
    """Expose only this environment's mocked tools while resolving an agent catalog."""
    if eval_environment is None:
        yield
        return
    token = _active_eval_tool_catalog.set(eval_environment)
    try:
        yield
    finally:
        _active_eval_tool_catalog.reset(token)


@contextmanager
def eval_guardrails_scope(enabled: bool | None) -> Iterator[None]:
    """Bind per-scenario eval guardrail enablement for the current request."""
    token = _active_eval_guardrails_enabled.set(enabled)
    try:
        yield
    finally:
        _active_eval_guardrails_enabled.reset(token)


@contextmanager
def eval_environment_scope(eval_environment: str | None) -> Iterator[None]:
    token = _active_eval_environment.set(eval_environment)
    try:
        yield
    finally:
        _active_eval_environment.reset(token)


@contextmanager
def eval_environment_prompt_catalog_scope(
    eval_environment: str | None, *, is_evaluation: bool = False
) -> Iterator[None]:
    """Isolate evaluation prompt builders and bind their fixture discovery catalogs."""
    token = _active_prompt_eval_environment.set(eval_environment)
    evaluation_token = _evaluation_prompt_active.set(is_evaluation or eval_environment is not None)
    try:
        yield
    finally:
        _evaluation_prompt_active.reset(evaluation_token)
        _active_prompt_eval_environment.reset(token)


@contextmanager
def optional_eval_environment_scope(eval_environment: str | None) -> Iterator[None]:
    """Enter ``eval_environment_scope`` when ``eval_environment`` is set; otherwise no-op."""
    if eval_environment is None:
        yield
        return
    with eval_environment_scope(eval_environment):
        yield


@contextmanager
def live_tool_scope(tool_name: str) -> Iterator[None]:
    token = _active_live_tool.set(tool_name)
    try:
        yield
    finally:
        _active_live_tool.reset(token)


@asynccontextmanager
async def verified_metadata_egress_scope(*, boundary: str, operation: str) -> AsyncIterator[None]:
    """Permit one registered producer's metadata operation on an exact verified attempt."""
    binding = active_eval_attempt()
    if binding is None:
        yield
        return
    contribution = eval_environment_registry.require(binding.request.eval_environment)
    if (
        active_eval_environment() != binding.request.eval_environment
        or contribution.verify_attempt is None
        or contribution.resolve_metadata_subject is None
        or evaluation_prompt_active()
    ):
        raise EvalEnvironmentError("metadata egress requires the active verified environment and metadata subject")
    if not isinstance(boundary, str) or not boundary or not isinstance(operation, str) or not operation:
        raise EvalEnvironmentError("metadata egress requires an exact boundary and operation")
    from framework.evals.attempt import verify_eval_attempt

    await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)
    token = _verified_metadata_egress.set((binding, boundary, operation))
    try:
        yield
    finally:
        _verified_metadata_egress.reset(token)


def guard_business_egress(*, boundary: str, operation: str | None = None) -> None:
    eval_environment = active_eval_environment()
    metadata = _verified_metadata_egress.get()
    if (
        eval_environment is None
        and not evaluation_prompt_active()
        and active_eval_attempt() is None
        and metadata is None
    ):
        return
    if (
        metadata is not None
        and not evaluation_prompt_active()
        and active_eval_attempt() == metadata[0]
        and eval_environment == metadata[0].request.eval_environment
        and (boundary, operation) == metadata[1:]
    ):
        return
    live_tool = active_live_tool()
    if eval_environment is not None and not evaluation_prompt_active() and live_tool is not None:
        from framework.evals.dispatcher import eval_environment_includes_tool

        if not eval_environment_includes_tool(eval_environment, live_tool):
            return
    raise ToolError(
        message="Live business-system network access is allowed only inside an unmocked eval tool.",
        tool_name=boundary,
        details={"eval_environment": eval_environment, "operation": operation},
        is_retryable=False,
        error_type="EVAL_ENVIRONMENT_EGRESS_BLOCKED",
    )


__all__ = [
    "verified_metadata_egress_scope",
    "active_eval_environment",
    "active_prompt_eval_environment",
    "evaluation_prompt_active",
    "active_eval_tool_catalog",
    "active_live_tool",
    "eval_guardrails_enabled",
    "eval_guardrails_scope",
    "eval_environment_tool_catalog_scope",
    "eval_environment_prompt_catalog_scope",
    "eval_environment_scope",
    "guard_business_egress",
    "live_tool_scope",
    "optional_eval_environment_scope",
]
