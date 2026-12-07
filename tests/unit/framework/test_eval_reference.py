from __future__ import annotations

import json
from pathlib import Path

import pytest

from framework.evals.reference import (
    CORE_EVAL_REFERENCE_DATETIME,
    eval_environment_guidance,
    eval_environment_reference_datetime,
)


def test_eval_environment_reference_datetime_for_generic() -> None:
    assert eval_environment_reference_datetime("generic") == CORE_EVAL_REFERENCE_DATETIME
    assert eval_environment_reference_datetime("demo") is None
    assert eval_environment_reference_datetime(None) is None


@pytest.mark.parametrize("environment", ["generic"])
def test_eval_environment_guidance_supplies_clock_without_coaching_tool_paths(environment) -> None:
    reminder = eval_environment_guidance(environment)
    assert reminder is not None
    assert "2026-07-15T12:00:00Z" in reminder
    assert "user's timezone" in reminder
    root = Path(__file__).resolve().parents[3]
    data = json.loads((root / "eval_environments" / environment / "ENVIRONMENT.json").read_text())
    assert all(interaction["tool"] not in reminder for interaction in data["interactions"])
    assert eval_environment_guidance("demo") is None


def test_reference_keeps_exporting_the_timezone_extensions_import():
    """Extensions import CORE_EVAL_TIMEZONE from framework.evals.reference."""
    from framework.evals import reference
    from framework.evals.builtin_environments import CORE_EVAL_TIMEZONE

    assert reference.CORE_EVAL_TIMEZONE == CORE_EVAL_TIMEZONE
    assert "CORE_EVAL_TIMEZONE" in reference.__all__
