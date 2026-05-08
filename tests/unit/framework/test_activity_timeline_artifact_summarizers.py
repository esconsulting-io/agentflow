"""Regression coverage for shared activity-timeline artifact summarization.

These tests lock the behavior introduced by the shared helper used by:
- ``account_activity_timeline``
- ``contact_activity_timeline``
- ``opportunity_activity_timeline``
"""

from __future__ import annotations

import sys
from types import ModuleType

from artifacts import _activity_timeline_shared
from framework.artifacts.defaults import load_artifact_defaults
from framework.tools.result_summarizers import _REGISTRY

load_artifact_defaults()


def _discovered_artifact_module(type_name: str) -> ModuleType:
    return sys.modules[f"framework.artifacts._discovered.{type_name}"]


account_artifact = _discovered_artifact_module("account_activity_timeline")
contact_artifact = _discovered_artifact_module("contact_activity_timeline")
opportunity_artifact = _discovered_artifact_module("opportunity_activity_timeline")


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

    summary = _activity_timeline_shared.summarize_activity_timeline(result)

    assert summary == {
        "subtitle": "9 items",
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
    summary = _activity_timeline_shared.summarize_activity_timeline({"scope": "contact", "scope_id": "003-xyz"})

    assert summary == {
        "subtitle": "0 items",
        "scope": "contact",
        "scope_id": "003-xyz",
        "total": 0,
        "types": [],
        "preview": [],
    }


def test_artifact_summarizers_delegate_to_shared_helper(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def _fake_shared(result: dict[str, object]) -> dict[str, object]:
        calls.append(result)
        return {"delegated": True}

    monkeypatch.setattr(account_artifact, "summarize_activity_timeline", _fake_shared)
    monkeypatch.setattr(contact_artifact, "summarize_activity_timeline", _fake_shared)
    monkeypatch.setattr(opportunity_artifact, "summarize_activity_timeline", _fake_shared)

    payload = {"scope": "account", "scope_id": "001-abc", "items": []}

    # Each caller wraps the shared helper with a ``title`` so the three
    # sibling artifacts produce distinct chips. ``delegated`` comes from
    # the mocked shared-helper return; ``title`` is each caller's.
    assert account_artifact.summarize(payload) == {
        "title": "Account activity timeline",
        "delegated": True,
    }
    assert contact_artifact.summarize(payload) == {
        "title": "Contact activity timeline",
        "delegated": True,
    }
    assert opportunity_artifact.summarize(payload) == {
        "title": "Opportunity activity timeline",
        "delegated": True,
    }

    assert calls == [payload, payload, payload]


def test_activity_timeline_tools_use_artifact_summarizers_in_cache_registry() -> None:
    assert _REGISTRY["get_account_activity_timeline"].summarizer is account_artifact.summarize
    assert _REGISTRY["get_contact_activity_timeline"].summarizer is contact_artifact.summarize
    assert _REGISTRY["get_opportunity_activity_timeline"].summarizer is opportunity_artifact.summarize
