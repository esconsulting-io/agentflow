"""Pin ISO 8601 ``Z``-suffix and explicit-offset parsing parity for framework
helpers (companion to ``tests/unit/tools/test_iso_z_suffix_parsing.py``,
which covers the tools/ subtree from PR #427).

Python 3.11's ``datetime.fromisoformat`` accepts both forms natively, so the
``str.replace("Z", "+00:00")`` preprocessing in framework/ and app/ is dead
code. These tests assert that the helpers produce identical results for
``Z`` and explicit ``+00:00`` inputs, with and without fractional seconds.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest


def test_parse_approval_datetime_handles_zulu_and_offset_identically() -> None:
    from framework.models.approval_models import parse_approval_datetime

    zulu = parse_approval_datetime("2026-04-25T13:00:00Z")
    offset = parse_approval_datetime("2026-04-25T13:00:00+00:00")
    assert zulu is not None
    assert zulu == offset
    assert zulu.tzinfo is timezone.utc

    fractional = parse_approval_datetime("2026-04-25T13:00:00.500Z")
    assert fractional is not None
    assert fractional.year == 2026 and fractional.microsecond == 500_000


def test_parse_approval_datetime_rejects_naive_datetime() -> None:
    from framework.models.approval_models import parse_approval_datetime

    naive = datetime(2026, 4, 25, 13, 0, 0)
    aware = naive.replace(tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="include a timezone"):
        parse_approval_datetime(naive)
    assert parse_approval_datetime(aware) == aware
    assert parse_approval_datetime(None) is None


def test_activity_parse_dt_handles_zulu_and_offset_identically() -> None:
    from framework.services.activity_timeline_service import _parse_dt

    assert _parse_dt(None) is None
    assert _parse_dt("") is None
    assert _parse_dt("not a date") is None

    zulu = _parse_dt("2026-04-25T13:00:00Z")
    offset = _parse_dt("2026-04-25T13:00:00+00:00")
    assert zulu == offset
    assert zulu.tzinfo is timezone.utc


def test_metadata_filtering_compares_zulu_and_offset_consistently() -> None:
    from framework.knowledge.mixins.metadata_filtering import _match_range

    # Range op evaluator: a Zulu value compared against a Zulu filter
    # vs. an offset value compared against an offset filter must match.
    zulu_match = _match_range(
        value="2026-04-25T13:00:00Z",
        filter_value={"$gte": "2026-04-25T12:00:00Z"},
    )
    offset_match = _match_range(
        value="2026-04-25T13:00:00+00:00",
        filter_value={"$gte": "2026-04-25T12:00:00+00:00"},
    )
    assert zulu_match is True
    assert offset_match is True

    zulu_fail = _match_range(
        value="2026-04-25T11:00:00Z",
        filter_value={"$gte": "2026-04-25T12:00:00Z"},
    )
    assert zulu_fail is False


def test_scoring_freshness_boost_handles_zulu_and_offset_dates() -> None:
    from framework.knowledge.base import Document
    from framework.knowledge.mixins.scoring import apply_freshness_boost

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    doc_recent_zulu = Document(id="1", content="x", metadata={"modified_date": now_iso})
    doc_recent_offset = Document(
        id="2",
        content="x",
        metadata={"modified_date": now_iso.replace("Z", "+00:00")},
    )

    boosted = apply_freshness_boost(
        [(doc_recent_zulu, 1.0), (doc_recent_offset, 1.0)],
        half_life_days=30,
    )

    # Both decayed by the same amount (≈ 0 days old). Scores should be close.
    assert boosted[0][1] == pytest.approx(boosted[1][1], rel=1e-6)
