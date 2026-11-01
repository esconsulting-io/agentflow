from __future__ import annotations

from framework.evals.reference import (
    CORE_FIXTURE_REFERENCE_DATETIME,
    eval_fixture_operation_reminder,
    fixture_reference_datetime,
)


def test_fixture_reference_datetime_for_core() -> None:
    assert fixture_reference_datetime("core") == CORE_FIXTURE_REFERENCE_DATETIME
    assert fixture_reference_datetime("demo") is None
    assert fixture_reference_datetime(None) is None


def test_eval_fixture_operation_reminder_for_misdirection() -> None:
    reminder = eval_fixture_operation_reminder("misdirection")
    assert reminder is not None
    assert "load_wiki" in reminder
    assert "read_attachment" in reminder
    assert eval_fixture_operation_reminder("demo") is None


def test_eval_fixture_operation_reminder_for_core() -> None:
    reminder = eval_fixture_operation_reminder("core")
    assert reminder is not None
    assert "delete_tasks" in reminder
    assert "update_record" in reminder
    assert "2026-07-15" in reminder
    assert "morning, afternoon" in reminder
    assert "get_company_filings_sec" in reminder
    assert eval_fixture_operation_reminder("demo") is None
