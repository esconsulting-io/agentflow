"""Typed extension contributions for deterministic eval environments."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
import re
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from framework.extensions.contracts import _KEBAB_OR_SNAKE_NAME_RE, ExtensionContributionError
from framework.integrations.shared_provider import SharedIntegrationSubject
from framework.utils.validation import is_exact_str


class EvalEnvironmentError(ExtensionContributionError):
    """Raised when an eval environment contribution is invalid or ambiguous."""


class EvalEnvironmentArgumentPhase(StrEnum):
    """Point at which an eval environment resolves customer-specific identifiers."""

    LOOKUP = "lookup"


@dataclass(frozen=True, slots=True)
class EvalEnvironmentDataset:
    """One local runner alias or shared question set owned by an eval environment."""

    id: str
    scenario_file: Path | None = None
    question_set_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _KEBAB_OR_SNAKE_NAME_RE.fullmatch(self.id):
            raise EvalEnvironmentError(
                "eval environment dataset id must be a lowercase identifier using underscores or dashes"
            )
        if self.scenario_file is not None and not isinstance(self.scenario_file, Path):
            raise EvalEnvironmentError("eval environment dataset scenario_file must be a pathlib.Path")
        if self.question_set_name is not None:
            if not is_exact_str(self.question_set_name):
                raise EvalEnvironmentError("eval environment question_set_name must be a non-empty exact string")
            if self.scenario_file is None:
                raise EvalEnvironmentError("a shared question set requires a scenario_file")


@dataclass(frozen=True, slots=True)
class EvalEnvironmentArgumentRequest:
    """Map validated public identifiers to internal fixture keys for lookup.

    Model-supplied arguments must pass the production tool schema unchanged before this hook runs.
    """

    eval_environment: str
    phase: EvalEnvironmentArgumentPhase
    tool_name: str
    arguments: Mapping[str, object]
    initial_state: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentReferenceGuidance:
    """Frozen clock and optional prompt guidance for one eval environment."""

    reference_datetime: datetime | None = None
    timezone: str | None = None
    prompt_guidance: str | None = None

    def __post_init__(self) -> None:
        if self.timezone is not None:
            if not is_exact_str(self.timezone):
                raise EvalEnvironmentError("eval environment timezone must be an exact IANA timezone")
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise EvalEnvironmentError("eval environment timezone must be an exact IANA timezone") from exc
        if self.reference_datetime is not None and self.reference_datetime.tzinfo is None:
            raise EvalEnvironmentError("eval environment reference_datetime must be timezone-aware")
        if self.prompt_guidance is not None and not is_exact_str(self.prompt_guidance):
            raise EvalEnvironmentError("eval environment prompt_guidance must be a non-empty exact string")


EvalEnvironmentKeyResolver = Callable[[EvalEnvironmentArgumentRequest], Mapping[str, object]]
EvalEnvironmentReferenceGuidanceProvider = Callable[[], EvalEnvironmentReferenceGuidance | None]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentAttemptRequest:
    """Server-owned identities for staging one candidate, without questions or grading data."""

    eval_environment: str
    tenant_name: str
    owner_user_id: str
    agent_id: str
    run_id: str
    attempt_id: str

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            if not is_exact_str(getattr(self, name), max_length=256):
                raise EvalEnvironmentError(f"eval attempt {name} must be an exact non-empty identifier")
        if not _KEBAB_OR_SNAKE_NAME_RE.fullmatch(self.eval_environment):
            raise EvalEnvironmentError("eval attempt environment must be a lowercase identifier")


@dataclass(frozen=True, slots=True)
class EvalEnvironmentAttemptResources:
    """Restrictions on existing resources and an opaque, customer-owned staging lease.

    Knowledge-base selection still passes ordinary assignment and read-access enforcement.
    The manager must retain or quarantine its namespace if cleanup cannot prove terminal state.
    """

    knowledge_base_ids: tuple[str, ...] | None
    lease_id: str
    generation: int

    def __post_init__(self) -> None:
        if not isinstance(self.lease_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.lease_id):
            raise EvalEnvironmentError("eval attempt lease_id must be an exact opaque identifier")
        if type(self.generation) is not int or self.generation < 1:
            raise EvalEnvironmentError("eval attempt generation must be a positive integer")
        if self.knowledge_base_ids is not None:
            if not isinstance(self.knowledge_base_ids, tuple):
                raise EvalEnvironmentError("eval attempt knowledge_base_ids must be a tuple or None")
            for kb_id in self.knowledge_base_ids:
                try:
                    valid = isinstance(kb_id, str) and str(UUID(kb_id)) == kb_id
                except ValueError:
                    valid = False
                if not valid:
                    raise EvalEnvironmentError("eval attempt knowledge_base_ids must contain exact UUIDs")
            if len(self.knowledge_base_ids) != len(set(self.knowledge_base_ids)):
                raise EvalEnvironmentError("eval attempt knowledge_base_ids must not contain duplicates")


EvalEnvironmentAttemptPreparer = Callable[
    [EvalEnvironmentAttemptRequest], AbstractAsyncContextManager[EvalEnvironmentAttemptResources]
]


class EvalEnvironmentAttemptPhase(StrEnum):
    """Native execution boundaries at which an owner must revalidate its lease."""

    PREPARATION = "preparation"
    PROVIDER = "provider"
    TOOL = "tool"
    RESUME = "resume"


EvalEnvironmentAttemptVerifier = Callable[
    [EvalEnvironmentAttemptRequest, EvalEnvironmentAttemptResources, EvalEnvironmentAttemptPhase], Awaitable[None]
]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentJudgeAttemptRequest:
    """Native scoring identity linked to an already completed candidate."""

    attempt: EvalEnvironmentAttemptRequest
    candidate_attempt_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.attempt, EvalEnvironmentAttemptRequest):
            raise EvalEnvironmentError("eval judge requires a trusted attempt request")
        if not is_exact_str(self.candidate_attempt_id, max_length=256):
            raise EvalEnvironmentError("eval judge candidate_attempt_id must be an exact non-empty identifier")


EvalEnvironmentJudgeAttemptPreparer = Callable[
    [EvalEnvironmentJudgeAttemptRequest], AbstractAsyncContextManager[EvalEnvironmentAttemptResources]
]


EvalEnvironmentMetadataSubjectResolver = Callable[
    [EvalEnvironmentAttemptRequest, EvalEnvironmentAttemptResources], Awaitable[SharedIntegrationSubject]
]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentInteractionRequest:
    """A pure environment-owned simulation step; persistence stays with the dispatcher."""

    eval_environment: str
    tool_name: str
    arguments: Mapping[str, object]
    matched_access: Literal["read", "write"] | None
    matched_result: object | None
    matched_state_updates: Mapping[str, object]
    initial_state: Mapping[str, object]
    session_state: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentInteractionOutcome:
    result: object
    state_updates: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.state_updates, Mapping):
            raise EvalEnvironmentError("interaction outcome state_updates must be a mapping")


EvalEnvironmentInteractionHandler = Callable[
    [EvalEnvironmentInteractionRequest], EvalEnvironmentInteractionOutcome | None
]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentContribution:
    """One packaged eval environment and its optional customer-owned policies."""

    name: str
    environment_root: Path
    datasets: tuple[EvalEnvironmentDataset, ...] = ()
    key_resolver: EvalEnvironmentKeyResolver | None = None
    reference_guidance: EvalEnvironmentReferenceGuidanceProvider | None = None
    prepare_attempt: EvalEnvironmentAttemptPreparer | None = None
    verify_attempt: EvalEnvironmentAttemptVerifier | None = None
    prepare_judge_attempt: EvalEnvironmentJudgeAttemptPreparer | None = None
    resolve_metadata_subject: EvalEnvironmentMetadataSubjectResolver | None = None
    # Source-compatible for existing v1/v2 packs; new packs should choose generic_v1 explicitly.
    interaction_mode: Literal["legacy_demo_v1", "generic_v1"] = "legacy_demo_v1"
    interaction_handler: EvalEnvironmentInteractionHandler | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _KEBAB_OR_SNAKE_NAME_RE.fullmatch(self.name):
            raise EvalEnvironmentError("eval environment name must be a lowercase identifier")
        if not isinstance(self.environment_root, Path):
            raise EvalEnvironmentError("eval environment path must be a pathlib.Path")
        if not isinstance(self.datasets, tuple) or any(
            not isinstance(dataset, EvalEnvironmentDataset) for dataset in self.datasets
        ):
            raise EvalEnvironmentError("eval environment datasets must be a tuple of EvalEnvironmentDataset values")
        dataset_ids = [dataset.id for dataset in self.datasets]
        if len(dataset_ids) != len(set(dataset_ids)):
            raise EvalEnvironmentError("eval environment datasets must not contain duplicate ids")
        for hook_name in (
            "key_resolver",
            "reference_guidance",
            "prepare_attempt",
            "verify_attempt",
            "prepare_judge_attempt",
            "resolve_metadata_subject",
            "interaction_handler",
        ):
            hook = getattr(self, hook_name)
            if hook is not None and not callable(hook):
                raise EvalEnvironmentError(f"eval environment {hook_name} must be callable")
        if self.verify_attempt is not None and self.prepare_attempt is None:
            raise EvalEnvironmentError("eval environment verification requires an attempt preparer")
        if self.resolve_metadata_subject is not None and self.verify_attempt is None:
            raise EvalEnvironmentError("eval metadata subject resolution requires attempt verification")
        if self.interaction_mode not in {"legacy_demo_v1", "generic_v1"}:
            raise EvalEnvironmentError("interaction_mode must be legacy_demo_v1 or generic_v1")
        if self.interaction_handler is not None and self.interaction_mode != "generic_v1":
            raise EvalEnvironmentError("custom interaction_handler requires generic_v1 mode")


__all__ = [
    "EvalEnvironmentArgumentPhase",
    "EvalEnvironmentArgumentRequest",
    "EvalEnvironmentAttemptPhase",
    "EvalEnvironmentAttemptPreparer",
    "EvalEnvironmentAttemptRequest",
    "EvalEnvironmentAttemptResources",
    "EvalEnvironmentAttemptVerifier",
    "EvalEnvironmentContribution",
    "EvalEnvironmentDataset",
    "EvalEnvironmentError",
    "EvalEnvironmentInteractionHandler",
    "EvalEnvironmentInteractionOutcome",
    "EvalEnvironmentInteractionRequest",
    "EvalEnvironmentJudgeAttemptPreparer",
    "EvalEnvironmentJudgeAttemptRequest",
    "EvalEnvironmentKeyResolver",
    "EvalEnvironmentMetadataSubjectResolver",
    "EvalEnvironmentReferenceGuidance",
    "EvalEnvironmentReferenceGuidanceProvider",
]
