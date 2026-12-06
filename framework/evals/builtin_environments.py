"""Built-in eval environment contributions."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from framework.extensions.eval_environments import EvalEnvironmentContribution, EvalEnvironmentReferenceGuidance

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)


def _generic_reference_guidance() -> EvalEnvironmentReferenceGuidance:
    from framework.evals.reference import (  # noqa: PLC0415  # LAYER-1: cycle via framework.evals.reference
        CORE_EVAL_TIMEZONE,
    )
    from framework.extensions.eval_environments import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.eval_environments (its registry calls this at import)
        EvalEnvironmentReferenceGuidance,
    )

    return EvalEnvironmentReferenceGuidance(
        reference_datetime=_REFERENCE_DATETIME,
        timezone=CORE_EVAL_TIMEZONE,
        prompt_guidance=(
            "<eval_environment_mode>\n"
            "The reference time for this evaluation is 2026-07-15T12:00:00Z. "
            "Resolve relative dates from this moment in the user's timezone.\n"
            "</eval_environment_mode>"
        ),
    )


def builtin_eval_environments() -> tuple[EvalEnvironmentContribution, ...]:
    """Return the immutable built-in contributions every `EvalEnvironmentRegistry` starts with.

    `generic` holds wiki pages, memories, knowledge bases, web research, calculator and goal-turn fixtures for the
    bundled agents and tools, and refuses unmocked calls outside its live tools. `demo` is a one-page smoke environment
    that leaves every unmocked call live. Product environments are contributed by extensions.
    """
    from framework.extensions.eval_environments import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.eval_environments (its registry calls this at import)
        EvalEnvironmentContribution,
        EvalEnvironmentDataset,
    )

    environment_root = _PROJECT_ROOT / "eval_environments"
    dataset_root = _PROJECT_ROOT / "eval_datasets" / "local"
    return (
        EvalEnvironmentContribution(
            name="demo",
            environment_root=environment_root / "demo",
            datasets=(
                EvalEnvironmentDataset(
                    id="demo_smoke",
                    scenario_file=dataset_root / "demo_smoke.json",
                    question_set_name="Demo smoke test",
                ),
                EvalEnvironmentDataset(id="local_demo_smoke", scenario_file=dataset_root / "demo_smoke.json"),
            ),
        ),
        EvalEnvironmentContribution(
            name="tool_selection",
            interaction_mode="generic_v1",
            environment_root=environment_root / "tool_selection",
            datasets=(
                EvalEnvironmentDataset(
                    id="bundled_tool_selection", scenario_file=dataset_root / "bundled_tool_selection.json"
                ),
            ),
        ),
        EvalEnvironmentContribution(
            name="generic",
            environment_root=environment_root / "generic",
            datasets=(
                EvalEnvironmentDataset(id="goal_behavior", scenario_file=dataset_root / "goal_behavior.json"),
                EvalEnvironmentDataset(
                    id="goal_unattended_self_test", scenario_file=dataset_root / "goal_unattended_self_test.json"
                ),
                EvalEnvironmentDataset(id="harness_scorecard", scenario_file=dataset_root / "harness_scorecard.json"),
                EvalEnvironmentDataset(id="memory_shorthand", scenario_file=dataset_root / "memory_shorthand.json"),
            ),
            reference_guidance=_generic_reference_guidance,
        ),
    )


__all__ = ["builtin_eval_environments"]
