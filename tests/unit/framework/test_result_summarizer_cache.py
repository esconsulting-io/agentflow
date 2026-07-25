from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sys
from types import SimpleNamespace

import pytest

from framework.tools import result_summarizers
from framework.tools.result_cache import CachedResultRef
from framework.tools.tool import _ClientBoundedToolResult

_CACHED_AT = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
_EXPIRES_AT = _CACHED_AT + timedelta(minutes=30)
_DISCOVERY_MODULE_PREFIXES = ("tools", "framework.artifacts._discovered")


def _is_discovery_module(module_name: str) -> bool:
    return any(module_name == prefix or module_name.startswith(f"{prefix}.") for prefix in _DISCOVERY_MODULE_PREFIXES)


def _snapshot_tool_registry(tool_registry):
    with tool_registry._lock:
        tool_descriptions = {name: tool.description for name, tool in tool_registry._tools_by_name.items()}
        global_state = {
            "tools_by_name": dict(tool_registry._tools_by_name),
            "tools_by_id": dict(tool_registry._tools_by_id),
            "sub_agent_evictability": dict(tool_registry._sub_agent_evictability),
            "tool_registration_hooks": list(tool_registry._tool_registration_hooks),
            "tool_descriptions": tool_descriptions,
        }
    with tool_registry._tenant_lock:
        tenant_states = dict(tool_registry._tenant_states)

    return global_state, tenant_states


def _restore_tool_registry(tool_registry, snapshot) -> None:
    global_state, tenant_states = snapshot

    with tool_registry._lock:
        tool_registry._tools_by_name.clear()
        tool_registry._tools_by_name.update(global_state["tools_by_name"])
        tool_registry._tools_by_id.clear()
        tool_registry._tools_by_id.update(global_state["tools_by_id"])
        tool_registry._sub_agent_evictability.clear()
        tool_registry._sub_agent_evictability.update(global_state["sub_agent_evictability"])
        tool_registry._tool_registration_hooks.clear()
        tool_registry._tool_registration_hooks.extend(global_state["tool_registration_hooks"])

        for tool_name, description in global_state["tool_descriptions"].items():
            tool = tool_registry._tools_by_name.get(tool_name)
            if tool is None:
                continue
            tool.description = description
            invalidate = getattr(tool, "_invalidate_openai_schema_cache", None)
            if callable(invalidate):
                invalidate()
            restored_definition = tool.get_tool_definition()
            assert restored_definition["function"]["description"] == description

    with tool_registry._tenant_lock:
        tool_registry._tenant_states.clear()
        tool_registry._tenant_states.update(tenant_states)


def _snapshot_artifact_registries():
    from framework.artifacts import (
        defaults as artifact_defaults,
        specs as artifact_specs,
        summarizers as artifact_summarizers,
    )

    return {
        "defaults": dict(artifact_defaults._DEFAULTS),
        "summarizers": dict(artifact_summarizers._SUMMARIZERS),
        "strict_types": set(artifact_summarizers._STRICT_TYPES),
        "event_actions": dict(artifact_specs._EVENT_ACTIONS),
        "event_schemas": dict(artifact_specs._EVENT_SCHEMAS),
        "event_follow_up_actions": dict(artifact_specs._EVENT_FOLLOW_UP_ACTIONS),
        "content_schemas": dict(artifact_specs._CONTENT_SCHEMAS),
        "state_schemas": dict(artifact_specs._STATE_SCHEMAS),
    }


def _restore_artifact_registries(snapshot) -> None:
    from framework.artifacts import (
        defaults as artifact_defaults,
        specs as artifact_specs,
        summarizers as artifact_summarizers,
    )

    artifact_defaults._DEFAULTS.clear()
    artifact_defaults._DEFAULTS.update(snapshot["defaults"])
    artifact_summarizers._SUMMARIZERS.clear()
    artifact_summarizers._SUMMARIZERS.update(snapshot["summarizers"])
    artifact_summarizers._STRICT_TYPES.clear()
    artifact_summarizers._STRICT_TYPES.update(snapshot["strict_types"])
    artifact_specs._EVENT_ACTIONS.clear()
    artifact_specs._EVENT_ACTIONS.update(snapshot["event_actions"])
    artifact_specs._EVENT_SCHEMAS.clear()
    artifact_specs._EVENT_SCHEMAS.update(snapshot["event_schemas"])
    artifact_specs._EVENT_FOLLOW_UP_ACTIONS.clear()
    artifact_specs._EVENT_FOLLOW_UP_ACTIONS.update(snapshot["event_follow_up_actions"])
    artifact_specs._CONTENT_SCHEMAS.clear()
    artifact_specs._CONTENT_SCHEMAS.update(snapshot["content_schemas"])
    artifact_specs._STATE_SCHEMAS.clear()
    artifact_specs._STATE_SCHEMAS.update(snapshot["state_schemas"])


def _restore_discovery_modules(previous_modules: set[str]) -> None:
    for module_name in list(sys.modules):
        if _is_discovery_module(module_name) and module_name not in previous_modules:
            sys.modules.pop(module_name, None)


def test_cached_tool_catalog_and_descriptions_match_summarizer_registry() -> None:
    from framework.artifacts.defaults import load_artifact_defaults
    from framework.registry import tool_registry
    from framework.tools.discovery import import_tool_modules

    tool_registry_snapshot = _snapshot_tool_registry(tool_registry)
    result_registry_snapshot = dict(result_summarizers._REGISTRY)
    artifact_registry_snapshot = _snapshot_artifact_registries()
    module_snapshot = {module_name for module_name in sys.modules if _is_discovery_module(module_name)}

    try:
        import_tool_modules()
        load_artifact_defaults()

        missing: list[str] = []
        cached_tool_names = {
            name for name, tool in tool_registry._tools_by_name.items() if getattr(tool, "cache", "never") != "never"
        }
        if cached_tool_names != set(result_summarizers._REGISTRY):
            missing.append(
                f"cache/catalog mismatch: cached={sorted(cached_tool_names)}, "
                f"summarized={sorted(result_summarizers._REGISTRY)}"
            )
        for tool_name in sorted(result_summarizers._REGISTRY):
            registered_tool = tool_registry.get_tool(tool_name)
            if registered_tool is None:
                missing.append(f"{tool_name}: not registered")
                continue
            description = registered_tool.get_tool_definition()["function"]["description"]
            if result_summarizers.CACHED_RESULT_DESCRIPTION_HINT not in description:
                missing.append(tool_name)

        assert missing == []
    finally:
        _restore_tool_registry(tool_registry, tool_registry_snapshot)
        result_summarizers._REGISTRY.clear()
        result_summarizers._REGISTRY.update(result_registry_snapshot)
        _restore_artifact_registries(artifact_registry_snapshot)
        _restore_discovery_modules(module_snapshot)


def test_cached_result_description_does_not_duplicate_exact_hint() -> None:
    description = result_summarizers._cached_result_description(
        f"Returns matching rows. {result_summarizers.CACHED_RESULT_DESCRIPTION_HINT}"
    )

    assert description == f"Returns matching rows. {result_summarizers.CACHED_RESULT_DESCRIPTION_HINT}"
    assert description.count(result_summarizers.CACHED_RESULT_DESCRIPTION_HINT) == 1


def test_cached_result_hints_match_get_cached_result_signature() -> None:
    assert "get_cached_result(cache_id=...)" in result_summarizers.CACHED_RESULT_DESCRIPTION_HINT
    assert "get_cached_result(cache_id=...)" in result_summarizers.CACHED_RESULT_USAGE_HINT
    assert "offset" not in result_summarizers.CACHED_RESULT_DESCRIPTION_HINT
    assert "offset" not in result_summarizers.CACHED_RESULT_USAGE_HINT
    assert "limit" not in result_summarizers.CACHED_RESULT_DESCRIPTION_HINT
    assert "limit" not in result_summarizers.CACHED_RESULT_USAGE_HINT


def test_cached_result_description_preserves_legitimate_large_results_phrase() -> None:
    description = result_summarizers._cached_result_description("Large results return up to 1000 rows.")

    assert description == f"Large results return up to 1000 rows. {result_summarizers.CACHED_RESULT_DESCRIPTION_HINT}"


def test_cached_result_description_only_deduplicates_suffix_hint() -> None:
    base_description = f"Quoted contract: {result_summarizers.CACHED_RESULT_DESCRIPTION_HINT} End quote."
    description = result_summarizers._cached_result_description(base_description)

    assert description == f"{base_description} {result_summarizers.CACHED_RESULT_DESCRIPTION_HINT}"


@pytest.mark.parametrize("cache", ["threshold", "always"])
def test_cached_result_hint_does_not_require_a_tool_name(cache: str) -> None:
    tool = SimpleNamespace(cache=cache, description="Nameless cached tool.")

    result_summarizers.apply_cached_result_description_hint(tool)

    assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT in tool.description
    assert tool.description.startswith("Nameless cached tool.")


@pytest.mark.asyncio
async def test_cache_large_result_initializes_artifact_summarizers(monkeypatch):
    calls: list[bool] = []

    monkeypatch.setattr(
        result_summarizers,
        "ensure_artifact_result_summarizers_initialized",
        lambda: calls.append(True),
    )

    with pytest.raises(RuntimeError, match="no registered result summarizer"):
        await result_summarizers.cache_large_result(
            result={"records": []},
            tool_name="not_registered",
            conversation_id="conv_1",
            mode="always",
        )
    assert calls == [True]


@pytest.mark.asyncio
async def test_unregistered_result_is_rejected_before_serialization(monkeypatch):
    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    with pytest.raises(RuntimeError, match="unregistered_large_fixture"):
        await result_summarizers.cache_large_result(
            result={"rows": [{"id": 1}]},
            tool_name="unregistered_large_fixture",
            conversation_id="conv_unregistered",
            mode="threshold",
        )


@pytest.mark.asyncio
async def test_deep_research_uses_registered_compact_cache_summary(monkeypatch):
    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["conversation_id"] = conversation_id
            captured["encoded_data"] = encoded_data
            captured["encoded_byte_length"] = encoded_byte_length
            captured["items_key"] = items_key
            captured["ttl_seconds"] = ttl_seconds
            return CachedResultRef(cache_id="cr_deepresearch", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    deep_research_result = {
        "type": "deep_research_result",
        "summary": "Answer. " + ("x" * 12_000),
        "sources": [
            {
                "title": "Source A",
                "url": "https://example.com/a",
                "date": "2026-07-01",
                "snippet": "A compact source snippet.",
                "query": "agentflow",
            }
        ],
        "iterations_used": 3,
        "confidence_score": 0.91,
        "research_metadata": {"total_findings": 1},
    }

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())

    cached = await result_summarizers.cache_large_result(
        deep_research_result, "deep_research", "conv_research", mode="threshold"
    )

    assert cached is not None
    assert cached["cache_id"] == "cr_deepresearch"
    assert captured["items_key"] == "sources"
    assert captured["ttl_seconds"] == result_summarizers.TTL_METADATA
    assert cached["summary"]["total_sources"] == 1
    assert cached["summary"]["sources"] == deep_research_result["sources"]
    assert "content" not in cached["summary"]["sources"][0]
    assert "detailed_findings" not in cached["summary"]
    assert "citations" not in cached["summary"]
    assert "research_metadata" not in cached["summary"]
    assert cached["summary"]["answer_preview"].endswith("... [truncated]")


def test_deep_research_summary_handles_non_dict_input() -> None:
    assert result_summarizers._summarize_deep_research(None) == {
        "title": "Deep research result",
        "answer_preview": "",
        "total_sources": 0,
        "sources": [],
    }


def test_deep_research_summary_handles_empty_dict_input() -> None:
    assert result_summarizers._summarize_deep_research({}) == {
        "title": "Deep research result",
        "answer_preview": "",
        "total_sources": 0,
        "sources": [],
    }


@pytest.mark.asyncio
async def test_cache_large_result_leaves_full_result_when_store_fails(monkeypatch):
    class _FailingCache:
        async def store_ref(self, *_args, **_kwargs):
            raise RuntimeError("cache unavailable")

    def _summarize(result: dict) -> dict:
        return {"total": len(result["items"])}

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _FailingCache())
    result_summarizers._REGISTRY["cache_failure_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_failure_fixture",
            conversation_id="conv_1",
            mode="always",
        )
    finally:
        result_summarizers._REGISTRY.pop("cache_failure_fixture", None)

    assert result is None


@pytest.mark.asyncio
async def test_cache_large_result_leaves_full_result_when_store_is_skipped(monkeypatch):
    class _SkippingCache:
        async def store_ref(self, *_args, **_kwargs):
            return None

    def _summarize(result: dict) -> dict:
        return {"total": len(result["items"])}

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _SkippingCache())
    result_summarizers._REGISTRY["cache_skip_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_skip_fixture",
            conversation_id="conv_1",
            mode="always",
        )
    finally:
        result_summarizers._REGISTRY.pop("cache_skip_fixture", None)

    assert result is None


@pytest.mark.asyncio
async def test_cache_large_result_returns_bounded_summary_when_result_exceeds_cache_limit(monkeypatch):
    class _OversizedCache:
        async def store_ref(self, *_args, **_kwargs):
            raise ValueError("Cached tool result exceeds 123 bytes")

    def _summarize(result: dict) -> dict:
        return {"total": len(result["items"])}

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _OversizedCache())
    result_summarizers._REGISTRY["cache_oversize_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_oversize_fixture",
            conversation_id="conv_1",
            mode="always",
        )
    finally:
        result_summarizers._REGISTRY.pop("cache_oversize_fixture", None)

    assert result is not None
    assert result["tool_name"] == "cache_oversize_fixture"
    assert result["summary"] == {"total": 3}
    assert "cache_error" in result
    assert "narrower query" in result["cache_error"]


@pytest.mark.asyncio
async def test_cache_large_result_is_best_effort_when_summarizer_fails(monkeypatch):
    def _summarize(_result: dict) -> dict:
        raise ValueError("bad summary")

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    result_summarizers._REGISTRY["summary_failure_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1]},
            tool_name="summary_failure_fixture",
            conversation_id="conv_1",
            mode="always",
        )
    finally:
        result_summarizers._REGISTRY.pop("summary_failure_fixture", None)

    assert result is None


def test_records_tool_summary_matches_artifact_preview_chrome():
    summary = result_summarizers._summarize_records(
        {
            "records": [
                {
                    "id": "acct-nvidia",
                    "object_type": "accounts",
                    "display_name": "NVIDIA",
                }
            ],
            "count": 1,
            "counts_by_object": {"accounts": 1},
        }
    )

    assert summary["title"] == "Accounts records"
    assert summary["subtitle"] == "1 total"
    assert summary["object_type"] == "accounts"


@pytest.mark.asyncio
async def test_search_meetings_cache_summary_caps_attendees_but_stores_full_payload(monkeypatch):
    attendees = [
        {
            "name": f"Attendee {index}",
            "email": f"attendee-{index}@example.com",
            "responseStatus": "accepted",
        }
        for index in range(15)
    ]
    result = {
        "count": 1,
        "meetings": [
            {
                "uuid": "meeting-1",
                "name": "Customer Sync",
                "attendees_count": len(attendees),
                "attendees": attendees,
            }
        ],
    }
    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["conversation_id"] = conversation_id
            captured["encoded_data"] = encoded_data
            captured["encoded_byte_length"] = encoded_byte_length
            captured["items_key"] = items_key
            captured["ttl_seconds"] = ttl_seconds
            return CachedResultRef(cache_id="cr_meetingsfull", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())

    cached = await result_summarizers.cache_large_result(result, "search_meetings", "conv_1", mode="always")

    assert cached is not None
    assert cached["cache_id"] == "cr_meetingsfull"
    assert captured["items_key"] == "meetings"
    stored = json.loads(captured["encoded_data"])
    assert len(stored["meetings"][0]["attendees"]) == 15

    preview_meeting = cached["summary"]["preview"][0]
    assert len(preview_meeting["attendees"]) == result_summarizers.MEETING_SUMMARY_ATTENDEE_LIMIT
    assert preview_meeting["attendees_count"] == 15


@pytest.mark.asyncio
async def test_emails_cache_summary_includes_drill_in_usage_hint(monkeypatch):
    result = {
        "total": 5,
        "emails": [
            {
                "email_id": f"email-{index}",
                "subject": f"Subject {index}",
                "from": "sender@example.com",
                "timestamp": "2026-06-23T12:00:00Z",
            }
            for index in range(5)
        ],
    }

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            return CachedResultRef(cache_id="cr_emailfull", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())

    cached = await result_summarizers.cache_large_result(result, "emails", "conv_emails", mode="always")

    assert cached is not None
    assert cached["cache_id"] == "cr_emailfull"
    assert cached["summary"]["total"] == 5
    assert len(cached["summary"]["preview"]) == 3
    assert "get_cached_result" in cached["summary"]["usage"]
    assert "cache_id" in cached["summary"]["usage"]


def test_account_information_summary_includes_drill_in_usage_hint() -> None:
    summary = result_summarizers._summarize_account_info(
        {
            "account": {"accountName": "Acme", "accountId": "acct-1"},
            "key_contacts": [{"firstName": "Ada", "lastName": "Lovelace", "title": "CTO"}],
            "open_opportunities": [{"name": "Renewal", "stageName": "Proposal", "amount": 1000}],
            "engagement": {"meeting_total_last_30d": 2, "email_total_last_30d": 5},
        }
    )

    assert summary["account_name"] == "Acme"
    assert summary["account_id"] == "acct-1"
    assert summary["contact_preview"] == [{"name": "Ada Lovelace", "title": "CTO"}]
    assert summary["opp_preview"] == [{"name": "Renewal", "stage": "Proposal", "amount": 1000}]
    assert "get_cached_result" in summary["usage"]
    assert "cache_id" in summary["usage"]


def test_account_information_summary_reads_live_compact_fields() -> None:
    summary = result_summarizers._summarize_account_info(
        {
            "account": {
                "id": "acct-1",
                "name": "Acme",
                "health_flag": "Green",
                "renewal_date": "2026-09-30",
            },
            "key_contacts": [
                {
                    "display_name": "Ada Lovelace",
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "title": "CTO",
                }
            ],
            "open_opportunities": [{"name": "Renewal", "stage_name": "Proposal", "amount": 1000}],
        }
    )

    assert summary["account_name"] == "Acme"
    assert summary["account_id"] == "acct-1"
    assert summary["health_flag"] == "Green"
    assert summary["renewal_date"] == "2026-09-30"
    assert summary["contact_preview"] == [{"name": "Ada Lovelace", "title": "CTO"}]
    assert summary["opp_preview"] == [{"name": "Renewal", "stage": "Proposal", "amount": 1000}]


def test_account_information_summary_reads_eval_fixture_fields() -> None:
    summary = result_summarizers._summarize_account_info(
        {
            "account": {
                "id": "acc-meridian-001",
                "name": "Meridian Labs",
                "healthFlag": "Green",
                "renewalDate": "2026-11-15",
            },
            "key_contacts": [
                {
                    "id": "con-elena-001",
                    "name": "Elena Torres",
                    "title": "Director of Product",
                }
            ],
        }
    )

    assert summary["account_name"] == "Meridian Labs"
    assert summary["account_id"] == "acc-meridian-001"
    assert summary["health_flag"] == "Green"
    assert summary["renewal_date"] == "2026-11-15"
    assert summary["contact_preview"] == [{"name": "Elena Torres", "title": "Director of Product"}]


def test_contact_information_summary_reads_live_and_fixture_name_shapes() -> None:
    live_summary = result_summarizers._summarize_contact_info(
        {
            "contact": {
                "id": "contact-1",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "title": "CTO",
                "email": "ada@example.com",
            },
            "account": {"id": "acct-1", "name": "Acme"},
        }
    )
    fixture_summary = result_summarizers._summarize_contact_info(
        {
            "contact": {"id": "con-elena-001", "name": "Elena Torres", "title": "Director of Product"},
            "account": {"id": "acc-meridian-001", "name": "Meridian Labs"},
        }
    )

    assert live_summary["contact_name"] == "Ada Lovelace"
    assert live_summary["account_name"] == "Acme"
    assert live_summary["account_id"] == "acct-1"
    assert fixture_summary["contact_name"] == "Elena Torres"
    assert fixture_summary["account_name"] == "Meridian Labs"


def test_record_fields_summary_preserves_canonical_names_and_write_guidance() -> None:
    summary = result_summarizers._summarize_record_fields(
        {
            "object_type": "contacts",
            "built_in_fields": [
                {"name": "firstName", "label": "First Name", "type": "text", "writable": True},
                {"name": "email", "label": "Email", "type": "text", "readonly": True, "writable": False},
            ],
            "fields": [
                {"name": "firstName", "type": "text", "writable": True},
                {"name": "leadSource", "type": "picklist", "writable": True},
            ],
            "metric_fields": [{"name": "meetingsLast30d", "type": "number", "writable": False}],
            "counts": {"built_in_fields": 2, "fields": 2, "metric_fields": 1},
        }
    )

    assert summary["built_in_field_names"] == ["firstName", "email"]
    assert summary["mapped_field_names"] == ["firstName", "leadSource"]
    assert summary["metric_field_names"] == ["meetingsLast30d"]
    assert summary["writable_field_names"] == ["firstName", "leadSource"]
    assert "exact canonical" in summary["usage"]
    assert "get_cached_result" in summary["usage"]


def test_tasks_tool_summary_includes_sidebar_artifact_ids():
    summary = result_summarizers._summarize_tasks(
        {
            "tasks": {
                "data": [
                    {"uuid": "task-1", "name": "Follow up", "completedAt": None, "priority": "high", "dueAt": None},
                    {
                        "uuid": " task-2 ",
                        "name": "Prep renewal",
                        "completedAt": "2026-06-21T15:00:00Z",
                        "priority": "medium",
                        "dueAt": "2026-06-30",
                    },
                    {"uuid": "", "name": "Skip blank"},
                ],
                "pagination": {"total": 5, "offset": 0, "limit": 3},
            }
        }
    )

    assert summary["title"] == "Tasks"
    assert summary["subtitle"] == "5 tasks"
    assert summary["page"] == {"offset": 0, "limit": 3, "returned": 3, "has_more": True}
    assert summary["task_uuids"] == ["task-1", "task-2"]
    assert summary["completion_counts"] == {"completed": 1, "outstanding": 2}
    assert summary["priority_counts"] == {"high": 1, "medium": 1}
    assert summary["due_date_counts"] == {"with_due_date": 1, "without_due_date": 2}
    assert summary["preview"] == [
        {
            "uuid": "task-1",
            "name": "Follow up",
            "completedAt": None,
            "priority": "high",
            "dueAt": None,
        },
        {
            "uuid": "task-2",
            "name": "Prep renewal",
            "completedAt": "2026-06-21T15:00:00Z",
            "priority": "medium",
            "dueAt": "2026-06-30",
        },
        {"name": "Skip blank"},
    ]


def test_tasks_tool_summary_accepts_flat_task_lists():
    summary = result_summarizers._summarize_tasks({"tasks": [{"uuid": "task-1", "name": "Follow up"}]})

    assert summary["title"] == "Tasks"
    assert summary["subtitle"] == "1 task"
    assert summary["total"] == 1
    assert summary["task_uuids"] == ["task-1"]
    assert summary["page"] == {"offset": 0, "limit": 1, "returned": 1, "has_more": False}


def test_tasks_tool_summary_treats_non_integer_pagination_as_missing():
    summary = result_summarizers._summarize_tasks(
        {
            "tasks": {
                "data": [{"uuid": "task-1"}, {"uuid": "task-2"}],
                "pagination": {"total": True, "offset": -1, "limit": 1.5},
            }
        }
    )

    assert summary["total"] == 2
    assert summary["page"] == {"offset": 0, "limit": 2, "returned": 2, "has_more": False}


def test_tasks_tool_summary_accepts_cached_task_uuid_summary_shape():
    summary = result_summarizers._summarize_tasks(
        {
            "task_uuids": ["task-1", " task-2 ", ""],
        }
    )

    assert summary["title"] == "Tasks"
    assert summary["subtitle"] == "2 tasks"
    assert summary["total"] == 2
    assert summary["task_uuids"] == ["task-1", "task-2"]


@pytest.mark.asyncio
async def test_list_tasks_always_caches_small_results(monkeypatch):
    result = {
        "tasks": {
            "data": [
                {
                    "uuid": "task-1",
                    "name": "Follow up",
                    "completedAt": None,
                    "priority": "high",
                    "dueAt": "2026-06-23",
                    "assignees": [{"userId": "user-1", "firstName": "Ada", "lastName": "Lovelace"}],
                },
            ],
            "pagination": {"total": 1, "offset": 0, "limit": 25},
        }
    }
    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["conversation_id"] = conversation_id
            captured["encoded_data"] = encoded_data
            captured["encoded_byte_length"] = encoded_byte_length
            captured["items_key"] = items_key
            captured["ttl_seconds"] = ttl_seconds
            return CachedResultRef(cache_id="cr_tasksummary", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())

    summary = await result_summarizers.cache_large_result(
        result=result,
        tool_name="list_tasks",
        conversation_id="conv_tasks",
        mode="always",
    )

    assert captured["conversation_id"] == "conv_tasks"
    assert captured["items_key"] == "tasks.data"
    assert captured["ttl_seconds"] == result_summarizers.TTL_CRM
    assert summary is not None
    assert summary["cache_id"] == "cr_tasksummary"
    assert summary["tool_name"] == "list_tasks"
    assert summary["summary"]["total"] == 1
    assert summary["summary"]["task_uuids"] == ["task-1"]
    assert summary["summary"]["page"] == {"offset": 0, "limit": 25, "returned": 1, "has_more": False}
    assert summary["summary"]["preview"] == [
        {
            "uuid": "task-1",
            "name": "Follow up",
            "completedAt": None,
            "dueAt": "2026-06-23",
            "priority": "high",
            "assignees": [{"userId": "user-1", "firstName": "Ada", "lastName": "Lovelace"}],
        }
    ]


def test_slack_tool_summaries_use_artifact_titles():
    channel_summary = result_summarizers._summarize_slack_channel_history(
        {"messages": [{"ts": "1"}, {"ts": "2"}], "has_more": True}
    )
    thread_summary = result_summarizers._summarize_slack_thread_history({"messages": [{"ts": "3"}]})
    plural_thread_summary = result_summarizers._summarize_slack_thread_history({"messages": [{"ts": "3"}, {"ts": "4"}]})

    assert channel_summary["title"] == "Slack channel history"
    assert channel_summary["subtitle"] == "2 messages"
    assert channel_summary["has_more"] is True
    assert thread_summary["title"] == "Slack thread history"
    assert thread_summary["subtitle"] == "1 reply"
    assert plural_thread_summary["subtitle"] == "2 replies"


@pytest.mark.asyncio
async def test_large_result_serialized_exactly_once_and_size_matches_stored_bytes(monkeypatch):
    """``cache_large_result`` must json.dumps the payload exactly once and hand
    ``ResultCache.store`` an ``encoded``/``encoded_byte_length`` pair that is
    self-consistent and equals a single canonical encode of that payload."""
    # ~1.5 MB result so it clears the threshold and exercises the real cache path.
    large_result = {"items": [{"id": i, "blob": "x" * 256} for i in range(6000)]}

    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["conversation_id"] = conversation_id
            captured["encoded_data"] = encoded_data
            captured["encoded_byte_length"] = encoded_byte_length
            captured["items_key"] = items_key
            captured["ttl_seconds"] = ttl_seconds
            return CachedResultRef(cache_id="cr_abc123def456", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    real_dumps = json.dumps
    payload_dumps_calls = 0

    def _counting_dumps(obj, *args, **kwargs):
        nonlocal payload_dumps_calls
        if obj is large_result:
            payload_dumps_calls += 1
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())
    monkeypatch.setattr(result_summarizers.json, "dumps", _counting_dumps)
    result_summarizers._REGISTRY["serialize_once_fixture"] = result_summarizers._CacheConfig(
        lambda r: {"total": len(r["items"])},
        "items",
        ttl_seconds=result_summarizers.TTL_CRM,
    )

    try:
        summary = await result_summarizers.cache_large_result(
            result=large_result,
            tool_name="serialize_once_fixture",
            conversation_id="conv_serialize_once",
            mode="threshold",
        )
    finally:
        result_summarizers._REGISTRY.pop("serialize_once_fixture", None)

    # The full payload is json.dumps'd exactly once across the whole cache path.
    assert payload_dumps_calls == 1

    canonical = real_dumps(large_result, ensure_ascii=False, separators=(",", ":"), default=str)
    assert captured["encoded_data"] == canonical
    # The size gate and the persisted bytes come from the SAME serialization.
    assert captured["encoded_byte_length"] == len(canonical.encode("utf-8"))
    assert captured["encoded_byte_length"] == len(captured["encoded_data"].encode("utf-8"))
    # Existing cache semantics (key/TTL/summary) are preserved.
    assert captured["items_key"] == "items"
    assert captured["ttl_seconds"] == result_summarizers.TTL_CRM
    assert summary == {
        "cache_id": "cr_abc123def456",
        "tool_name": "serialize_once_fixture",
        "summary": {"total": 6000},
        "cached_at": "2026-05-31T12:00:00+00:00",
        "expires_at": "2026-05-31T12:30:00+00:00",
    }


@pytest.mark.asyncio
async def test_cache_large_result_recovers_full_value_behind_client_bounded_preview(monkeypatch):
    """A client-bounded event preview must not corrupt the durable cache.

    When a tool result exceeds the event content cap it is wrapped in a
    truncated preview for the wire. The cache/summary path must still see the
    full result, not the lossy preview.
    """
    full_result = {"items": [{"id": i} for i in range(2500)]}
    preview = {"truncated": True, "preview": "...", "omitted_chars": 999}
    bounded = _ClientBoundedToolResult(preview, full_result)

    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["encoded_data"] = encoded_data
            return CachedResultRef(cache_id="cr_123456abcdef", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())
    result_summarizers._REGISTRY["unbounded_fixture"] = result_summarizers._CacheConfig(
        lambda r: {"total": len(r["items"])},
        "items",
    )

    try:
        summary = await result_summarizers.cache_large_result(
            result=bounded,
            tool_name="unbounded_fixture",
            conversation_id="conv_unbounded",
            mode="always",
        )
    finally:
        result_summarizers._REGISTRY.pop("unbounded_fixture", None)

    assert summary is not None, "cache must use the full value, not the truncated preview"
    assert summary["summary"] == {"total": 2500}
    # The persisted bytes are the full result, not the preview placeholder.
    assert '"truncated"' not in str(captured["encoded_data"])
    assert '"items"' in str(captured["encoded_data"])


@pytest.mark.asyncio
async def test_small_threshold_result_skips_serialization(monkeypatch):
    """A tiny threshold-cached result returns None without serializing it."""
    small_result = {"rows": [{"id": 1, "name": "Acme"}]}

    real_dumps = json.dumps
    payload_dumps_calls = 0

    def _counting_dumps(obj, *args, **kwargs):
        nonlocal payload_dumps_calls
        if obj is small_result:
            payload_dumps_calls += 1
        return real_dumps(obj, *args, **kwargs)

    def _explode():
        raise AssertionError("cache must not be touched for a small result")

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", _explode)
    monkeypatch.setattr(result_summarizers.json, "dumps", _counting_dumps)
    result_summarizers._REGISTRY["small_threshold_fixture"] = result_summarizers._CacheConfig(
        lambda result: {"total": len(result["rows"])},
        "rows",
    )
    try:
        summary = await result_summarizers.cache_large_result(
            result=small_result,
            tool_name="small_threshold_fixture",
            conversation_id="conv_small",
            mode="threshold",
        )
    finally:
        result_summarizers._REGISTRY.pop("small_threshold_fixture", None)

    assert summary is None
    assert payload_dumps_calls == 0


def test_json_length_reaches_below_and_above_threshold():
    assert not result_summarizers._json_length_reaches({"a": 1, "b": "x"}, 10000)
    # An upper bound never under-reports, so a genuinely large payload reaches it.
    big = {"rows": [{"id": i, "blob": "y" * 200} for i in range(500)]}
    assert result_summarizers._json_length_reaches(big, 10000)


def test_json_length_reaches_exits_early_on_huge_container():
    # A million-element list must short-circuit on the structural count, not walk.
    assert result_summarizers._json_length_reaches(list(range(1_000_000)), 10000)


def test_json_length_reaches_is_a_true_upper_bound():
    # Whenever it reports "below", the real serialized length is below too.
    for payload in (
        {},
        {"k": "v"},
        {"items": [1, 2, 3], "note": "short"},
        ["a", "b", {"nested": True, "n": None}],
        {"unicode": "café résumé", "num": 3.14159},
    ):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if not result_summarizers._json_length_reaches(payload, 10000):
            assert len(encoded) < 10000
