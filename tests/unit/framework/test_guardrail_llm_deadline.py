from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("value", [None, "135", "0", "-1", "nan", "1.5"])
def test_the_background_guardrail_deadline_is_a_positive_integer_from_its_own_setting(value: str | None) -> None:
    """Fails when the background deadline does not default to 120 seconds, is not read from its own setting
    independently of the blocking one, or a process starts with an invalid value."""
    environment = os.environ.copy()
    name = "GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS"
    environment.pop(name, None)
    environment["GUARDRAIL_LLM_TIMEOUT_SECONDS"] = "7"
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from agentflow_core.config import settings; "
                "print(settings.DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT, "
                "settings.DEFAULT_GUARDRAIL_REQUEST_TIMEOUT)"
            ),
        ],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if value in (None, "135"):
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{120 if value is None else 135} 7"
    else:
        assert result.returncode != 0
        assert name in result.stderr
