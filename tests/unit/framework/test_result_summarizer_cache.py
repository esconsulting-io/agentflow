from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from framework.tools import result_summarizers
from framework.tools.result_cache import CachedResultRef
from framework.tools.tool import _ClientBoundedToolResult

_CACHED_AT = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
_EXPIRES_AT = _CACHED_AT + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_cache_large_result_initializes_artifact_summarizers(monkeypatch):
    calls: list[bool] = []

    monkeypatch.setattr(
        result_summarizers,
        "ensure_artifact_result_summarizers_initialized",
        lambda: calls.append(True),
    )

    result = await result_summarizers.cache_large_result(
        result={"records": []},
        tool_name="not_registered",
        conversation_id="conv_1",
    )

    assert result is None
    assert calls == [True]


@pytest.mark.asyncio
async def test_unregistered_oversized_result_gets_generic_cache_ref(monkeypatch):
    large_result = {"rows": [{"id": i, "blob": "x" * 128} for i in range(120)]}
    captured: dict[str, object] = {}

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            captured["conversation_id"] = conversation_id
            captured["encoded_data"] = encoded_data
            captured["encoded_byte_length"] = encoded_byte_length
            captured["items_key"] = items_key
            captured["ttl_seconds"] = ttl_seconds
            return CachedResultRef(cache_id="cr_fedcba654321", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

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

    summary = await result_summarizers.cache_large_result(
        result=large_result,
        tool_name="unregistered_large_fixture",
        conversation_id="conv_unregistered",
    )

    assert payload_dumps_calls == 1
    assert captured["conversation_id"] == "conv_unregistered"
    assert captured["items_key"] == "rows"
    assert captured["ttl_seconds"] == result_summarizers.DEFAULT_TTL_SECONDS
    assert captured["encoded_byte_length"] == len(str(captured["encoded_data"]).encode("utf-8"))
    assert summary is not None
    assert summary["cache_id"] == "cr_fedcba654321"
    assert summary["tool_name"] == "unregistered_large_fixture"
    assert summary["summary_type"] == "generic_large_result"
    assert summary["summary"]["list_fields"] == {"rows": 120}


@pytest.mark.asyncio
async def test_unregistered_oversized_result_bounds_generic_nested_preview(monkeypatch):
    large_text = "x" * 5_000
    large_result = {
        "name": "nested_fixture",
        "details": {
            "description": large_text,
            "children": [{"id": "child_1", "notes": large_text}],
        },
    }

    class _RecordingCache:
        async def store_ref(self, conversation_id, encoded_data, encoded_byte_length, *, items_key, ttl_seconds):
            return CachedResultRef(cache_id="cr_nestedpreview", cached_at=_CACHED_AT, expires_at=_EXPIRES_AT)

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _RecordingCache())

    result = await result_summarizers.cache_large_result(
        result=large_result,
        tool_name="unregistered_nested_fixture",
        conversation_id="conv_unregistered",
    )

    assert result is not None
    nested_preview = result["summary"]["nested_preview"]["details"]
    assert len(nested_preview["description"]) < len(large_text)
    assert nested_preview["description"].endswith("... [truncated]")
    assert len(nested_preview["children"][0]["notes"]) < len(large_text)
    assert nested_preview["children"][0]["notes"].endswith("... [truncated]")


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
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_failure_fixture",
            conversation_id="conv_1",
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
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_skip_fixture",
            conversation_id="conv_1",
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
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_oversize_fixture",
            conversation_id="conv_1",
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
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1]},
            tool_name="summary_failure_fixture",
            conversation_id="conv_1",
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

    cached = await result_summarizers.cache_large_result(result, "search_meetings", "conv_1")

    assert cached is not None
    assert cached["cache_id"] == "cr_meetingsfull"
    assert captured["items_key"] == "meetings"
    stored = json.loads(captured["encoded_data"])
    assert len(stored["meetings"][0]["attendees"]) == 15

    preview_meeting = cached["summary"]["preview"][0]
    assert len(preview_meeting["attendees"]) == result_summarizers.MEETING_SUMMARY_ATTENDEE_LIMIT
    assert preview_meeting["attendees_count"] == 15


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
        cache_threshold=result_summarizers.CACHE_THRESHOLD,
    )

    try:
        summary = await result_summarizers.cache_large_result(
            result=large_result,
            tool_name="serialize_once_fixture",
            conversation_id="conv_serialize_once",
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
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        summary = await result_summarizers.cache_large_result(
            result=bounded,
            tool_name="unbounded_fixture",
            conversation_id="conv_unbounded",
        )
    finally:
        result_summarizers._REGISTRY.pop("unbounded_fixture", None)

    assert summary is not None, "cache must use the full value, not the truncated preview"
    assert summary["summary"] == {"total": 2500}
    # The persisted bytes are the full result, not the preview placeholder.
    assert '"truncated"' not in str(captured["encoded_data"])
    assert '"items"' in str(captured["encoded_data"])


@pytest.mark.asyncio
async def test_small_unregistered_result_skips_serialization(monkeypatch):
    """A tiny unregistered result returns None without serializing it."""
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

    summary = await result_summarizers.cache_large_result(
        result=small_result,
        tool_name="unregistered_small_fixture",
        conversation_id="conv_small",
    )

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
