"""The shared Retry-After parser: RFC 9110 delay-seconds and HTTP-dates, nothing else."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agentflow_core.utils import http_headers
from agentflow_core.utils.http_headers import parse_retry_after

_NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_headers, "utc_now_aware", lambda: _NOW)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("0", 0.0),
        ("120", 120.0),
        (" 7 ", 7.0),
        ("2.5", 2.5),
        ("Tue, 08 Dec 2026 12:00:30 GMT", 30.0),
        ("Tue, 08 Dec 2026 11:59:00 GMT", 0.0),
    ],
)
def test_delay_seconds_and_http_dates_are_parsed(value: str, seconds: float) -> None:
    assert parse_retry_after(value) == seconds


@pytest.mark.parametrize(
    "value",
    [None, "", "9" * 400, "-1", "+5", "1e3", "inf", "nan", ".5", "5.", "٣", "soon", "Tue, 08 Dec 2026 12:00:30 -0000"],
)
def test_values_that_are_neither_give_none(value: str | None) -> None:
    assert parse_retry_after(value) is None
