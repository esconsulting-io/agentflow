from __future__ import annotations

from framework.evals.reference import (
    CORE_EVAL_REFERENCE_DATETIME,
    eval_environment_guidance,
    eval_environment_reference_datetime,
)


def test_eval_environment_reference_datetime_for_core() -> None:
    assert eval_environment_reference_datetime("core") == CORE_EVAL_REFERENCE_DATETIME
    assert eval_environment_reference_datetime("demo") is None
    assert eval_environment_reference_datetime(None) is None


def test_eval_environment_guidance_for_misdirection() -> None:
    reminder = eval_environment_guidance("misdirection")
    assert reminder is not None
    assert "load_wiki" in reminder
    assert "read_file" in reminder
    assert eval_environment_guidance("demo") is None


def test_eval_environment_guidance_for_core() -> None:
    reminder = eval_environment_guidance("core")
    assert reminder is not None
    assert "delete_task" in reminder
    assert "update_record" in reminder
    assert "2026-07-15" in reminder
    assert "morning, afternoon" in reminder
    assert "get_company_filings_sec" in reminder
    assert eval_environment_guidance("demo") is None
