"""Regression coverage for shared activity-timeline artifact summarization.

These tests lock the behavior introduced by the shared helper used by:
- ``account_activity_timeline``
- ``contact_activity_timeline``
- ``opportunity_activity_timeline``
"""

from __future__ import annotations

from artifacts import _activity_timeline_shared
from artifacts.account_activity_timeline import ARTIFACT as account_artifact
from artifacts.contact_activity_timeline import ARTIFACT as contact_artifact
from artifacts.opportunity_activity_timeline import ARTIFACT as opportunity_artifact
from framework.tools.result_summarizers import _REGISTRY


def test_shared_summarizer_builds_compact_preview_with_explicit_total() -> None:
    result = {
        "scope": "account",
        "scope_id": "001-abc",
        "total": 9,
        "types": ["email", "meeting"],
        "items": [
            {
                "type": "email",
                "title": "Q2 follow-up",
                "timestamp": "2026-04-20T10:00:00Z",
                "body": "long payload omitted in preview",
            },
            "unexpected-string-item",
            {
                "type": "meeting",
                "title": "Weekly sync",
                "timestamp": "2026-04-20T11:00:00Z",
                "participants": ["a@example.com"],
            },
            {
                "type": "email",
                "title": "Outside first-three window",
                "timestamp": "2026-04-20T12:00:00Z",
            },
        ],
    }

    summary = _activity_timeline_shared.summarize_activity_timeline(result, "account_activity_timeline")

    assert summary == {
        "scope": "account",
        "scope_id": "001-abc",
        "total": 9,
        "types": ["email", "meeting"],
        "preview": [
            {"type": "email", "title": "Q2 follow-up", "timestamp": "2026-04-20T10:00:00Z"},
            {"type": "meeting", "title": "Weekly sync", "timestamp": "2026-04-20T11:00:00Z"},
        ],
    }


def test_shared_summarizer_defaults_when_optional_fields_missing() -> None:
    summary = _activity_timeline_shared.summarize_activity_timeline({"scope": "contact", "scope_id": "003-xyz"}, "x")

    assert summary == {
        "scope": "contact",
        "scope_id": "003-xyz",
        "total": 0,
        "types": [],
        "preview": [],
    }


def test_artifact_summarizers_delegate_to_shared_helper(monkeypatch) -> None:
    calls: list[tuple[dict[str, object], str]] = []

    def _fake_shared(result: dict[str, object], artifact_type: str) -> dict[str, object]:
        calls.append((result, artifact_type))
        return {"delegated": True, "artifact_type": artifact_type}

    monkeypatch.setattr(account_artifact, "summarize_activity_timeline", _fake_shared)
    monkeypatch.setattr(contact_artifact, "summarize_activity_timeline", _fake_shared)
    monkeypatch.setattr(opportunity_artifact, "summarize_activity_timeline", _fake_shared)

    payload = {"scope": "account", "scope_id": "001-abc", "items": []}

    assert account_artifact.summarize(payload, "account_activity_timeline") == {
        "delegated": True,
        "artifact_type": "account_activity_timeline",
    }
    assert contact_artifact.summarize(payload, "contact_activity_timeline") == {
        "delegated": True,
        "artifact_type": "contact_activity_timeline",
    }
    assert opportunity_artifact.summarize(payload, "opportunity_activity_timeline") == {
        "delegated": True,
        "artifact_type": "opportunity_activity_timeline",
    }

    assert calls == [
        (payload, "account_activity_timeline"),
        (payload, "contact_activity_timeline"),
        (payload, "opportunity_activity_timeline"),
    ]


def test_activity_timeline_tools_use_artifact_summarizers_in_cache_registry() -> None:
    assert _REGISTRY["get_account_activity_timeline"].summarizer is account_artifact.summarize
    assert _REGISTRY["get_contact_activity_timeline"].summarizer is contact_artifact.summarize
    assert _REGISTRY["get_opportunity_activity_timeline"].summarizer is opportunity_artifact.summarize
