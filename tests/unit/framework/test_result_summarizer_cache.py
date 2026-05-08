from __future__ import annotations

import pytest

from framework.tools import result_summarizers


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
async def test_cache_large_result_is_best_effort_when_store_fails(monkeypatch):
    class _FailingCache:
        async def store(self, *_args, **_kwargs):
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


def test_tasks_tool_summary_includes_sidebar_artifact_ids():
    summary = result_summarizers._summarize_tasks(
        {
            "tasks": {
                "data": [
                    {"uuid": "task-1", "name": "Follow up"},
                    {"uuid": " task-2 ", "name": "Prep renewal"},
                    {"uuid": "", "name": "Skip blank"},
                ],
                "pagination": {"total": 2},
            }
        }
    )

    assert summary["title"] == "Tasks"
    assert summary["subtitle"] == "2 tasks"
    assert summary["task_uuids"] == ["task-1", "task-2"]


def test_tasks_tool_summary_accepts_flat_task_lists():
    summary = result_summarizers._summarize_tasks({"tasks": [{"uuid": "task-1", "name": "Follow up"}]})

    assert summary["title"] == "Tasks"
    assert summary["subtitle"] == "1 task"
    assert summary["total"] == 1
    assert summary["task_uuids"] == ["task-1"]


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
