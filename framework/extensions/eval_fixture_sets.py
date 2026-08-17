"""Typed extension contributions for deterministic eval fixture sets."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
import re
import threading

_FIXTURE_SET_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_DATASET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class EvalFixtureSetError(ValueError):
    """Raised when an eval fixture contribution is invalid or ambiguous."""


class EvalFixtureArgumentPhase(StrEnum):
    """Point at which a fixture pack resolves customer-specific identifiers."""

    PRE_VALIDATION = "pre_validation"
    LOOKUP = "lookup"


class EvalFixtureToolPolicy(StrEnum):
    """Whether a fixture-backed eval should run or stub one tool."""

    LIVE = "live"
    FIXTURE = "fixture"


@dataclass(frozen=True, slots=True)
class EvalFixtureDataset:
    """One dashboard dataset alias owned by a fixture set."""

    id: str
    scenario_file: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _DATASET_ID_RE.fullmatch(self.id):
            raise EvalFixtureSetError("eval fixture dataset id must be lowercase snake_case")
        if self.scenario_file is not None and not isinstance(self.scenario_file, Path):
            raise EvalFixtureSetError("eval fixture dataset scenario_file must be a pathlib.Path")


@dataclass(frozen=True, slots=True)
class EvalFixtureArgumentRequest:
    """Typed request for fixture-pack-specific tool argument resolution."""

    fixture_set: str
    phase: EvalFixtureArgumentPhase
    tool_name: str
    arguments: Mapping[str, object]
    initial_state: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class EvalFixtureReferenceGuidance:
    """Frozen clock and optional prompt reminder for one fixture world."""

    reference_datetime: datetime | None = None
    operation_reminder: str | None = None

    def __post_init__(self) -> None:
        if self.reference_datetime is not None and self.reference_datetime.tzinfo is None:
            raise EvalFixtureSetError("eval fixture reference_datetime must be timezone-aware")
        if self.operation_reminder is not None and (
            not self.operation_reminder or self.operation_reminder != self.operation_reminder.strip()
        ):
            raise EvalFixtureSetError("eval fixture operation_reminder must be a non-empty exact string")


@dataclass(frozen=True, slots=True)
class EvalFixtureExternalOperationRequest:
    """Provider-neutral external operation offered to a fixture pack."""

    fixture_set: str
    transport: str
    operation_name: str
    payload: Mapping[str, object] | None
    tool_name: str


EvalFixtureKeyResolver = Callable[[EvalFixtureArgumentRequest], Mapping[str, object]]
EvalFixtureReferenceGuidanceProvider = Callable[[], EvalFixtureReferenceGuidance | None]
EvalFixtureLiveToolPolicy = Callable[[str], EvalFixtureToolPolicy | None]
EvalFixtureExternalOperationDispatcher = Callable[
    [EvalFixtureExternalOperationRequest],
    Awaitable[Mapping[str, object] | None],
]


@dataclass(frozen=True, slots=True)
class EvalFixtureSetContribution:
    """One packaged fixture world and its optional customer-owned policies."""

    name: str
    fixture_root: Path
    datasets: tuple[EvalFixtureDataset, ...] = ()
    key_resolver: EvalFixtureKeyResolver | None = None
    reference_guidance: EvalFixtureReferenceGuidanceProvider | None = None
    live_tool_policy: EvalFixtureLiveToolPolicy | None = None
    external_operation_dispatcher: EvalFixtureExternalOperationDispatcher | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _FIXTURE_SET_RE.fullmatch(self.name):
            raise EvalFixtureSetError("eval fixture set name must be a lowercase identifier")
        if not isinstance(self.fixture_root, Path):
            raise EvalFixtureSetError("eval fixture set fixture_root must be a pathlib.Path")
        if not isinstance(self.datasets, tuple) or any(
            not isinstance(dataset, EvalFixtureDataset) for dataset in self.datasets
        ):
            raise EvalFixtureSetError("eval fixture set datasets must be a tuple of EvalFixtureDataset values")
        dataset_ids = [dataset.id for dataset in self.datasets]
        if len(dataset_ids) != len(set(dataset_ids)):
            raise EvalFixtureSetError("eval fixture set datasets must not contain duplicate ids")
        for hook_name in (
            "key_resolver",
            "reference_guidance",
            "live_tool_policy",
            "external_operation_dispatcher",
        ):
            hook = getattr(self, hook_name)
            if hook is not None and not callable(hook):
                raise EvalFixtureSetError(f"eval fixture set {hook_name} must be callable")


class EvalFixtureSetRegistry:
    """Deterministic process-local registry for core and extension fixture sets."""

    def __init__(self) -> None:
        self._fixture_sets: dict[str, EvalFixtureSetContribution] = {}
        self._datasets: dict[str, tuple[str, Path | None]] = {}
        self._lock = threading.RLock()

    def register(self, contribution: EvalFixtureSetContribution) -> None:
        if not isinstance(contribution, EvalFixtureSetContribution):
            raise EvalFixtureSetError("eval fixture contribution must be an EvalFixtureSetContribution")
        self._validate_packaged_paths(contribution)
        with self._lock:
            existing = self._fixture_sets.get(contribution.name)
            if existing == contribution:
                return
            if existing is not None:
                raise EvalFixtureSetError(f"eval fixture set {contribution.name!r} is already registered")
            duplicate_datasets = sorted(dataset.id for dataset in contribution.datasets if dataset.id in self._datasets)
            if duplicate_datasets:
                raise EvalFixtureSetError(f"eval fixture dataset ids are already registered: {duplicate_datasets}")
            self._fixture_sets[contribution.name] = contribution
            for dataset in contribution.datasets:
                self._datasets[dataset.id] = (contribution.name, dataset.scenario_file)

    @staticmethod
    def _validate_packaged_paths(contribution: EvalFixtureSetContribution) -> None:
        if not contribution.fixture_root.is_absolute():
            raise EvalFixtureSetError("eval fixture set fixture_root must be an absolute path")
        fixture_root = contribution.fixture_root.resolve()
        if not fixture_root.is_dir():
            raise EvalFixtureSetError(f"eval fixture set fixture_root is not a directory: {fixture_root}")
        world_file = fixture_root / "world.v1.json"
        if not world_file.is_file():
            raise EvalFixtureSetError(f"eval fixture set fixture_root has no world.v1.json: {fixture_root}")
        for dataset in contribution.datasets:
            scenario_file = dataset.scenario_file
            if scenario_file is None:
                continue
            if not scenario_file.is_absolute():
                raise EvalFixtureSetError(f"eval fixture dataset {dataset.id!r} scenario_file must be an absolute path")
            if not scenario_file.is_file():
                raise EvalFixtureSetError(
                    f"eval fixture dataset {dataset.id!r} scenario_file does not exist: {scenario_file}"
                )

    def get(self, name: str) -> EvalFixtureSetContribution | None:
        with self._lock:
            return self._fixture_sets.get(name)

    def require(self, name: str) -> EvalFixtureSetContribution:
        contribution = self.get(name)
        if contribution is None:
            raise EvalFixtureSetError(f"Unknown eval fixture set {name!r}")
        return contribution

    def resolve_dataset(self, dataset_id: str) -> tuple[str, Path | None] | None:
        with self._lock:
            return self._datasets.get(dataset_id)

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._fixture_sets))

    def snapshot(self) -> tuple[dict[str, EvalFixtureSetContribution], dict[str, tuple[str, Path | None]]]:
        with self._lock:
            return dict(self._fixture_sets), dict(self._datasets)

    def restore(
        self,
        snapshot: tuple[dict[str, EvalFixtureSetContribution], dict[str, tuple[str, Path | None]]],
    ) -> None:
        fixture_sets, datasets = snapshot
        with self._lock:
            self._fixture_sets = dict(fixture_sets)
            self._datasets = dict(datasets)


eval_fixture_set_registry = EvalFixtureSetRegistry()


def register_eval_fixture_set(contribution: EvalFixtureSetContribution) -> None:
    """Register a fixture set from an extension's explicit registration callback."""
    eval_fixture_set_registry.register(contribution)


__all__ = [
    "EvalFixtureArgumentPhase",
    "EvalFixtureArgumentRequest",
    "EvalFixtureDataset",
    "EvalFixtureExternalOperationDispatcher",
    "EvalFixtureExternalOperationRequest",
    "EvalFixtureKeyResolver",
    "EvalFixtureLiveToolPolicy",
    "EvalFixtureReferenceGuidance",
    "EvalFixtureReferenceGuidanceProvider",
    "EvalFixtureSetContribution",
    "EvalFixtureSetError",
    "EvalFixtureSetRegistry",
    "EvalFixtureToolPolicy",
    "eval_fixture_set_registry",
    "register_eval_fixture_set",
]
