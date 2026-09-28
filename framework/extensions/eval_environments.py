"""Typed extension contributions for deterministic eval environments."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
import re
import threading

_EVAL_ENVIRONMENT_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_DATASET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class EvalEnvironmentError(ValueError):
    """Raised when an eval environment contribution is invalid or ambiguous."""


class EvalEnvironmentArgumentPhase(StrEnum):
    """Point at which an eval environment resolves customer-specific identifiers."""

    PRE_VALIDATION = "pre_validation"
    LOOKUP = "lookup"


@dataclass(frozen=True, slots=True)
class EvalEnvironmentDataset:
    """One local runner alias or shared question set owned by an eval environment."""

    id: str
    scenario_file: Path | None = None
    question_set_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _DATASET_ID_RE.fullmatch(self.id):
            raise EvalEnvironmentError("eval environment dataset id must be lowercase snake_case")
        if self.scenario_file is not None and not isinstance(self.scenario_file, Path):
            raise EvalEnvironmentError("eval environment dataset scenario_file must be a pathlib.Path")
        if self.question_set_name is not None:
            if not isinstance(self.question_set_name, str) or not self.question_set_name.strip():
                raise EvalEnvironmentError("eval environment question_set_name must be a non-empty string")
            if self.question_set_name != self.question_set_name.strip():
                raise EvalEnvironmentError("eval environment question_set_name must not have surrounding whitespace")
            if self.scenario_file is None:
                raise EvalEnvironmentError("a shared question set requires a scenario_file")


@dataclass(frozen=True, slots=True)
class EvalEnvironmentArgumentRequest:
    """Typed request for eval-environment-specific tool argument resolution.

    ``argument_schemas`` is the JSON schema of each top-level argument exactly as the tool declares it to the model
    (so a resolver can map an environment key to the identifier shape a field's ``pattern`` requires). It is only
    populated in the ``PRE_VALIDATION`` phase; ``LOOKUP`` matches already-validated arguments and passes ``{}``.
    """

    eval_environment: str
    phase: EvalEnvironmentArgumentPhase
    tool_name: str
    arguments: Mapping[str, object]
    initial_state: Mapping[str, object]
    argument_schemas: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentReferenceGuidance:
    """Frozen clock and optional prompt guidance for one eval environment."""

    reference_datetime: datetime | None = None
    prompt_guidance: str | None = None

    def __post_init__(self) -> None:
        if self.reference_datetime is not None and self.reference_datetime.tzinfo is None:
            raise EvalEnvironmentError("eval environment reference_datetime must be timezone-aware")
        if self.prompt_guidance is not None and (
            not self.prompt_guidance or self.prompt_guidance != self.prompt_guidance.strip()
        ):
            raise EvalEnvironmentError("eval environment prompt_guidance must be a non-empty exact string")


EvalEnvironmentKeyResolver = Callable[[EvalEnvironmentArgumentRequest], Mapping[str, object]]
EvalEnvironmentReferenceGuidanceProvider = Callable[[], EvalEnvironmentReferenceGuidance | None]


@dataclass(frozen=True, slots=True)
class EvalEnvironmentContribution:
    """One packaged eval environment and its optional customer-owned policies."""

    name: str
    environment_root: Path
    datasets: tuple[EvalEnvironmentDataset, ...] = ()
    key_resolver: EvalEnvironmentKeyResolver | None = None
    reference_guidance: EvalEnvironmentReferenceGuidanceProvider | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _EVAL_ENVIRONMENT_RE.fullmatch(self.name):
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
        ):
            hook = getattr(self, hook_name)
            if hook is not None and not callable(hook):
                raise EvalEnvironmentError(f"eval environment {hook_name} must be callable")


class EvalEnvironmentRegistry:
    """Deterministic process-local registry for core and extension eval environments."""

    def __init__(self) -> None:
        self._environments: dict[str, EvalEnvironmentContribution] = {}
        self._datasets: dict[str, tuple[str, Path | None]] = {}
        self._lock = threading.RLock()

    def register(self, contribution: EvalEnvironmentContribution) -> None:
        if not isinstance(contribution, EvalEnvironmentContribution):
            raise EvalEnvironmentError("eval environment contribution must be an EvalEnvironmentContribution")
        self._validate_packaged_paths(contribution)
        with self._lock:
            existing = self._environments.get(contribution.name)
            if existing == contribution:
                return
            if existing is not None:
                raise EvalEnvironmentError(f"eval environment {contribution.name!r} is already registered")
            duplicate_datasets = sorted(dataset.id for dataset in contribution.datasets if dataset.id in self._datasets)
            if duplicate_datasets:
                raise EvalEnvironmentError(f"eval environment dataset ids are already registered: {duplicate_datasets}")
            self._environments[contribution.name] = contribution
            for dataset in contribution.datasets:
                self._datasets[dataset.id] = (contribution.name, dataset.scenario_file)

    @staticmethod
    def _validate_packaged_paths(contribution: EvalEnvironmentContribution) -> None:
        if not contribution.environment_root.is_absolute():
            raise EvalEnvironmentError("eval environment path must be an absolute path")
        environment_root = contribution.environment_root.resolve()
        if not environment_root.is_dir():
            raise EvalEnvironmentError(f"eval environment path is not a directory: {environment_root}")
        environment_file = environment_root / "ENVIRONMENT.json"
        if not environment_file.is_file():
            raise EvalEnvironmentError(f"eval environment has no ENVIRONMENT.json: {environment_root}")
        for dataset in contribution.datasets:
            scenario_file = dataset.scenario_file
            if scenario_file is None:
                continue
            if not scenario_file.is_absolute():
                raise EvalEnvironmentError(
                    f"eval environment dataset {dataset.id!r} scenario_file must be an absolute path"
                )
            if not scenario_file.is_file():
                raise EvalEnvironmentError(
                    f"eval environment dataset {dataset.id!r} scenario_file does not exist: {scenario_file}"
                )

    def get(self, name: str) -> EvalEnvironmentContribution | None:
        with self._lock:
            return self._environments.get(name)

    def require(self, name: str) -> EvalEnvironmentContribution:
        contribution = self.get(name)
        if contribution is None:
            raise EvalEnvironmentError(f"Unknown eval environment {name!r}")
        return contribution

    def resolve_dataset(self, dataset_id: str) -> tuple[str, Path | None] | None:
        with self._lock:
            return self._datasets.get(dataset_id)

    def question_set_datasets(self) -> tuple[tuple[str, EvalEnvironmentDataset], ...]:
        """Return explicitly published, read-only packaged question sets."""
        with self._lock:
            return tuple(
                sorted(
                    (
                        (environment.name, dataset)
                        for environment in self._environments.values()
                        for dataset in environment.datasets
                        if dataset.question_set_name is not None
                    ),
                    key=lambda item: (item[0], item[1].question_set_name, item[1].id),
                )
            )

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._environments))

    def snapshot(self) -> tuple[dict[str, EvalEnvironmentContribution], dict[str, tuple[str, Path | None]]]:
        with self._lock:
            return dict(self._environments), dict(self._datasets)

    def restore(
        self,
        snapshot: tuple[dict[str, EvalEnvironmentContribution], dict[str, tuple[str, Path | None]]],
    ) -> None:
        environments, datasets = snapshot
        with self._lock:
            self._environments = dict(environments)
            self._datasets = dict(datasets)


eval_environment_registry = EvalEnvironmentRegistry()


def register_eval_environment(contribution: EvalEnvironmentContribution) -> None:
    """Register an eval environment from an extension's explicit registration callback."""
    eval_environment_registry.register(contribution)


__all__ = [
    "EvalEnvironmentArgumentPhase",
    "EvalEnvironmentArgumentRequest",
    "EvalEnvironmentDataset",
    "EvalEnvironmentKeyResolver",
    "EvalEnvironmentReferenceGuidance",
    "EvalEnvironmentReferenceGuidanceProvider",
    "EvalEnvironmentContribution",
    "EvalEnvironmentError",
    "EvalEnvironmentRegistry",
    "eval_environment_registry",
    "register_eval_environment",
]
