"""Process-local registry of core and extension eval environments.

Kept apart from ``eval_environments``, which holds the contribution types: every registry starts with core's built-in
environments, and those are built from the same types.
"""

from __future__ import annotations

from pathlib import Path
import threading

from framework.evals.builtin_environments import builtin_eval_environments
from framework.extensions.eval_environments import (
    EvalEnvironmentContribution,
    EvalEnvironmentDataset,
    EvalEnvironmentError,
)


class EvalEnvironmentRegistry:
    """Deterministic process-local registry for core and extension eval environments.

    Every registry starts with core's built-in eval environments registered.
    """

    def __init__(self) -> None:

        self._environments: dict[str, EvalEnvironmentContribution] = {}
        self._lock = threading.RLock()
        for contribution in builtin_eval_environments():
            self.register(contribution)

    def register(self, contribution: EvalEnvironmentContribution) -> None:
        if not isinstance(contribution, EvalEnvironmentContribution):
            raise EvalEnvironmentError("eval environment contribution must be an EvalEnvironmentContribution")
        self._validate_packaged_paths(contribution)
        with self._lock:
            if contribution.name in self._environments:
                raise EvalEnvironmentError(f"eval environment {contribution.name!r} is already registered")
            registered_ids = {
                dataset.id for environment in self._environments.values() for dataset in environment.datasets
            }
            duplicate_datasets = sorted(dataset.id for dataset in contribution.datasets if dataset.id in registered_ids)
            if duplicate_datasets:
                raise EvalEnvironmentError(f"eval environment dataset ids are already registered: {duplicate_datasets}")
            self._environments[contribution.name] = contribution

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
            for environment in self._environments.values():
                for dataset in environment.datasets:
                    if dataset.id == dataset_id:
                        return environment.name, dataset.scenario_file
        return None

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

    def snapshot(self) -> dict[str, EvalEnvironmentContribution]:
        with self._lock:
            return dict(self._environments)

    def restore(self, environments: dict[str, EvalEnvironmentContribution]) -> None:
        with self._lock:
            self._environments = dict(environments)


eval_environment_registry = EvalEnvironmentRegistry()


def register_eval_environment(contribution: EvalEnvironmentContribution) -> None:
    """Register an eval environment from an extension's explicit registration callback."""
    eval_environment_registry.register(contribution)


__all__ = [
    "EvalEnvironmentRegistry",
    "eval_environment_registry",
    "register_eval_environment",
]
