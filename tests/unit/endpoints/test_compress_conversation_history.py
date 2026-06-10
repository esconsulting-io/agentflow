import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import conversation_compression_jobs as jobs_mod, execution as exec_mod
from app.middleware.auth0_middleware import Auth0User
from framework.agents.agent import Agent
from framework.models.executable import EventType
from framework.services.conversation_service import ConversationService


def test_conversation_compression_result_fails_when_summary_is_not_persisted():
    result = jobs_mod.conversation_compression_result(
        conversation_id="conv-manual",
        original_message_count=4,
        pruned=[
            {
                "role": "user",
                "content": "<system_events><conversation_summary>Manual summary</conversation_summary></system_events>",
            },
            {"role": "user", "content": "u2"},
        ],
        checkpoint=None,
    )

    assert result["status"] == "failed"
    assert result["summary_created"] is True
    assert result["checkpoint_persisted"] is False
    assert "could not be saved" in result["message"]


def test_conversation_compression_result_fails_when_checkpoint_is_stale():
    result = jobs_mod.conversation_compression_result(
        conversation_id="conv-manual",
        original_message_count=4,
        pruned=[
            {
                "role": "user",
                "content": "<system_events><conversation_summary>Fresh summary</conversation_summary></system_events>",
            },
            {"role": "user", "content": "u2"},
        ],
        checkpoint={
            "summary_text": "Old summary",
            "covered_until_seq": 1,
            "updated_at": "2026-05-07T00:00:00+00:00",
        },
    )

    assert result["status"] == "failed"
    assert result["summary_created"] is True
    assert result["summary_text"] == "Fresh summary"
    assert result["checkpoint_persisted"] is False
    assert "could not be saved" in result["message"]


@pytest.mark.asyncio
async def test_compress_endpoint_hands_long_summary_to_background(monkeypatch):
    async def _allow_access(conversation_id: str, user_id: str, **kwargs) -> None:
        assert conversation_id == "conv-manual"
        assert user_id == "auth0|test"
        assert kwargs.get("required_access_level") == "editor"

    async def _get_agent_by_id(agent_id: str):
        assert agent_id == "MainAgent"
        config = SimpleNamespace(
            max_conversation_messages=50,
            keep_messages=30,
            enable_summarization=True,
        )
        return SimpleNamespace(config=config, llm_service=object())

    async def _rebuild_history(
        conversation_id: str,
        parent_call_id: str | None = None,
        include_seq_map: bool = False,
    ):
        assert conversation_id == "conv-manual"
        assert parent_call_id is None
        assert include_seq_map is True
        return (
            [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "u2"},
            ],
            [None, 1, 2, 3],
        )

    release_summary = asyncio.Event()
    captured_kwargs: dict = {}

    async def _slow_manage(self, history, **kwargs):  # noqa: ANN001
        captured_kwargs.update(kwargs)
        await release_summary.wait()
        return [
            {"role": "system", "content": "system"},
            {
                "role": "user",
                "content": "<system_events><conversation_summary>Manual summary</conversation_summary></system_events>",
            },
            {"role": "user", "content": "u2"},
        ]

    async def _get_checkpoint(_conversation_id: str):
        return {
            "summary_text": "Manual summary",
            "covered_until_seq": 2,
            "updated_at": "2026-05-07T00:00:00+00:00",
        }

    async def _try_acquire_sse_slot(*, tenant_id: str, user_id: str) -> bool:
        assert tenant_id == "test-tenant"
        assert user_id == "auth0|test"
        return True

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    created_jobs: list[tuple[tuple, dict]] = []
    saved_results: list[tuple[str, list[dict]]] = []
    completed_jobs: list[str] = []
    failed_jobs: list[tuple[str, str]] = []

    async def _create_job(*args, **kwargs):
        created_jobs.append((args, kwargs))

    async def _delete_job(_job_id: str):
        raise AssertionError("No terminal job should be deleted in this path")

    async def _save_results(job_id: str, records: list[dict]) -> None:
        saved_results.append((job_id, records))

    async def _mark_completed(job_id: str) -> None:
        completed_jobs.append(job_id)

    async def _mark_failed(job_id: str, message: str) -> None:
        failed_jobs.append((job_id, message))

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_completed", _mark_completed)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)
    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_rebuild_history))
    monkeypatch.setattr(exec_mod.ConversationMemoryManager, "manage_conversation_history", _slow_manage)
    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(exec_mod, "MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(exec_mod, "MANUAL_COMPRESSION_MAX_WAIT_SECONDS", 0.02)

    current_user = Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        id="MainAgent",
        conversation_id="conv-manual",
        current_user=current_user,
    )
    events = [event async for event in stream]

    release_summary.set()
    await asyncio.sleep(0.05)

    assert captured_kwargs["summarize_even_if_under_limit"] is True
    assert captured_kwargs["allow_background_checkpoint_refresh"] is False
    assert captured_kwargs["force_refresh_summary"] is False
    assert any(
        event.type == EventType.DELTA and isinstance(event.content, dict) and event.content.get("status") == "running"
        for event in events
    )
    terminal = events[-1]
    assert terminal.type == EventType.END
    event_call_ids = {event.call_id for event in events if getattr(event, "call_id", None)}
    assert len(event_call_ids) == 1
    compression_call_id = event_call_ids.pop()
    assert compression_call_id.startswith("compress_")
    assert compression_call_id != "compress_conv-manual"
    assert terminal.content["result"]["status"] == "running_background"
    assert "running in the background" in terminal.content["result"]["message"]
    assert terminal.content["result"]["background_job_id"].startswith("manual_conversation_compression:")
    assert created_jobs
    create_args, create_kwargs = created_jobs[0]
    assert create_kwargs["status_at_creation"] == "processing"
    assert create_args[1] == "auth0|test"
    assert create_args[2] == [{"conversation_id": "conv-manual", "agent_id": "MainAgent"}]
    assert create_args[3].operation == jobs_mod.MANUAL_COMPRESSION_JOB_OPERATION
    assert create_args[3].tenant_id == "test-tenant"
    assert create_args[3].idempotency_key == "conversation_compression:conv-manual"
    assert create_args[3].config["managed_by"] == jobs_mod.SELF_MANAGED_JOB_MARKER
    assert completed_jobs == [terminal.content["result"]["background_job_id"]]
    assert saved_results[0][0] == terminal.content["result"]["background_job_id"]
    assert saved_results[0][1][0]["success"] is True
    assert saved_results[0][1][0]["result"]["summary_text"] == "Manual summary"
    assert failed_jobs == []


@pytest.mark.asyncio
async def test_compress_endpoint_rejects_duplicate_summary_before_stream(monkeypatch):
    async def _allow_access(conversation_id: str, user_id: str, **kwargs) -> None:
        assert conversation_id == "conv-manual"
        assert user_id == "auth0|test"
        assert kwargs.get("required_access_level") == "editor"

    async def _find_job_by_idempotency_key(**_kwargs):
        return {"id": "manual_conversation_compression:existing-job", "status": "processing"}

    async def _unexpected_sse_slot(**_kwargs) -> bool:
        raise AssertionError("SSE slot should not be acquired for a duplicate summary request")

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _unexpected_sse_slot)

    current_user = Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
    )

    with pytest.raises(exec_mod.HTTPException) as exc_info:
        await exec_mod.compress_conversation_history(
            id="MainAgent",
            conversation_id="conv-manual",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 409
    assert "already running" in exc_info.value.detail["message"]
    assert exc_info.value.detail["background_job_id"] == "manual_conversation_compression:existing-job"


@pytest.mark.asyncio
async def test_compress_endpoint_marks_background_job_failed_when_stream_setup_fails(monkeypatch):
    async def _allow_access(_conversation_id: str, _user_id: str, **_kwargs) -> None:
        return None

    async def _try_acquire_sse_slot(**_kwargs) -> bool:
        return True

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    async def _create_job(*_args, **_kwargs):
        return None

    async def _get_agent_by_id(_agent_id: str):
        raise RuntimeError("agent unavailable")

    saved_results: list[tuple[str, list[dict]]] = []
    failed_jobs: list[tuple[str, str]] = []

    async def _save_results(job_id: str, records: list[dict]) -> None:
        saved_results.append((job_id, records))

    async def _mark_failed(job_id: str, message: str) -> None:
        failed_jobs.append((job_id, message))

    async def _mark_completed(_job_id: str) -> None:
        raise AssertionError("Failed setup must not complete the background job")

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_completed", _mark_completed)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)

    current_user = Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        id="MainAgent",
        conversation_id="conv-manual",
        current_user=current_user,
    )
    events = [event async for event in stream]
    await asyncio.sleep(0.01)

    assert events[-1].type == EventType.ERROR
    assert events[-1].content["error_message"] == "agent unavailable"
    assert saved_results[0][1][0]["success"] is False
    assert saved_results[0][1][0]["error"] == "agent unavailable"
    assert failed_jobs == [(saved_results[0][0], "agent unavailable")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker_failure_type", "marker_failure_message"),
    [(RuntimeError, "job store unavailable"), (asyncio.CancelledError, "job store cancelled")],
)
async def test_compress_endpoint_preserves_original_compaction_error_if_job_failure_marking_fails(
    monkeypatch,
    marker_failure_type,
    marker_failure_message,
):
    async def _allow_access(_conversation_id: str, _user_id: str, **_kwargs) -> None:
        return None

    async def _get_agent_by_id(_agent_id: str):
        config = SimpleNamespace(
            max_conversation_messages=50,
            keep_messages=30,
            enable_summarization=True,
        )
        return SimpleNamespace(config=config, llm_service=object())

    async def _rebuild_history(
        _conversation_id: str,
        parent_call_id: str | None = None,
        include_seq_map: bool = False,
    ):
        assert parent_call_id is None
        assert include_seq_map is True
        return ([{"role": "user", "content": "hello"}], [1])

    async def _raise_manage(self, _history, **_kwargs):  # noqa: ANN001
        raise RuntimeError("summary failed")

    async def _try_acquire_sse_slot(**_kwargs) -> bool:
        return True

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    async def _create_job(*_args, **_kwargs):
        return None

    failed_job_attempts: list[tuple[str, str]] = []

    async def _fail_manual_compression_job(job_id: str, exc: BaseException) -> None:
        failed_job_attempts.append((job_id, str(exc)))
        raise marker_failure_type(marker_failure_message)

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(exec_mod, "fail_manual_compression_job", _fail_manual_compression_job)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)
    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_rebuild_history))
    monkeypatch.setattr(exec_mod.ConversationMemoryManager, "manage_conversation_history", _raise_manage)

    current_user = Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        id="MainAgent",
        conversation_id="conv-manual",
        current_user=current_user,
    )
    events = [event async for event in stream]

    assert events[-1].type == EventType.ERROR
    assert events[-1].content["error_message"] == "summary failed"
    assert len(failed_job_attempts) == 1
    failed_job_id, failed_job_error = failed_job_attempts[0]
    assert failed_job_id.startswith("manual_conversation_compression:")
    assert failed_job_error == "summary failed"


@pytest.mark.asyncio
async def test_fail_manual_compression_job_best_effort_suppresses_cancelled_error(monkeypatch):
    async def _fail_manual_compression_job(_job_id: str, _exc: BaseException) -> None:
        raise asyncio.CancelledError("job store cancelled")

    monkeypatch.setattr(jobs_mod, "fail_manual_compression_job", _fail_manual_compression_job)

    await jobs_mod.fail_manual_compression_job_best_effort("manual_conversation_compression:job", RuntimeError("boom"))


@pytest.mark.asyncio
async def test_compress_endpoint_creates_durable_job_before_sse_capacity_check(monkeypatch):
    async def _allow_access(_conversation_id: str, _user_id: str, **_kwargs) -> None:
        return None

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    call_order: list[str] = []
    saved_results: list[tuple[str, list[dict]]] = []
    failed_jobs: list[tuple[str, str]] = []

    async def _create_job(*_args, **_kwargs):
        call_order.append("create_job")

    async def _try_acquire_sse_slot(**_kwargs) -> bool:
        call_order.append("sse_slot")
        return False

    async def _save_results(job_id: str, records: list[dict]) -> None:
        saved_results.append((job_id, records))

    async def _mark_failed(job_id: str, message: str) -> None:
        failed_jobs.append((job_id, message))

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(exec_mod, "try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)

    current_user = Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
    )

    with pytest.raises(exec_mod.HTTPException) as exc_info:
        await exec_mod.compress_conversation_history(
            id="MainAgent",
            conversation_id="conv-manual",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 503
    assert call_order == ["create_job", "sse_slot"]
    assert saved_results[0][1][0]["success"] is False
    assert "Server at streaming capacity" in saved_results[0][1][0]["error"]
    assert failed_jobs == [(saved_results[0][0], "503: Server at streaming capacity")]


@pytest.mark.asyncio
async def test_prepare_manual_compression_job_maps_create_race_to_existing_job(monkeypatch):
    find_calls = 0

    async def _find_job_by_idempotency_key(**_kwargs):
        nonlocal find_calls
        find_calls += 1
        if find_calls == 1:
            return None
        return {"id": "manual_conversation_compression:existing-job", "status": "processing"}

    async def _create_job(*_args, **_kwargs):
        raise IntegrityError("insert background job", {}, Exception("duplicate key"))

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)

    with pytest.raises(jobs_mod.HTTPException) as exc_info:
        await jobs_mod.prepare_manual_compression_job(
            job_id="manual_conversation_compression:new-job",
            tenant_id="test-tenant",
            user_id="auth0|test",
            conversation_id="conv-manual",
            agent_id="MainAgent",
        )

    assert exc_info.value.status_code == 409
    assert "already running" in exc_info.value.detail["message"]
    assert exc_info.value.detail["background_job_id"] == "manual_conversation_compression:existing-job"


@pytest.mark.asyncio
async def test_prepare_manual_compression_job_retries_after_terminal_create_race(monkeypatch):
    find_calls = 0
    create_calls = 0
    deleted_jobs: list[str] = []

    async def _find_job_by_idempotency_key(**_kwargs):
        nonlocal find_calls
        find_calls += 1
        if find_calls == 1:
            return None
        return {"id": "manual_conversation_compression:finished-job", "status": "completed"}

    async def _create_job(*_args, **_kwargs):
        nonlocal create_calls
        create_calls += 1
        if create_calls == 1:
            raise IntegrityError("insert background job", {}, Exception("duplicate key"))

    async def _delete_job(job_id: str):
        deleted_jobs.append(job_id)

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)

    await jobs_mod.prepare_manual_compression_job(
        job_id="manual_conversation_compression:new-job",
        tenant_id="test-tenant",
        user_id="auth0|test",
        conversation_id="conv-manual",
        agent_id="MainAgent",
    )

    assert create_calls == 2
    assert deleted_jobs == ["manual_conversation_compression:finished-job"]


@pytest.mark.asyncio
async def test_prepare_manual_compression_job_maps_retry_create_race_to_existing_job(monkeypatch):
    find_calls = 0
    create_calls = 0
    deleted_jobs: list[str] = []

    async def _find_job_by_idempotency_key(**_kwargs):
        nonlocal find_calls
        find_calls += 1
        if find_calls == 1:
            return None
        if find_calls == 2:
            return {"id": "manual_conversation_compression:finished-job", "status": "completed"}
        return {"id": "manual_conversation_compression:racing-job", "status": "processing"}

    async def _create_job(*_args, **_kwargs):
        nonlocal create_calls
        create_calls += 1
        raise IntegrityError("insert background job", {}, Exception("duplicate key"))

    async def _delete_job(job_id: str):
        deleted_jobs.append(job_id)

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)

    with pytest.raises(jobs_mod.HTTPException) as exc_info:
        await jobs_mod.prepare_manual_compression_job(
            job_id="manual_conversation_compression:new-job",
            tenant_id="test-tenant",
            user_id="auth0|test",
            conversation_id="conv-manual",
            agent_id="MainAgent",
        )

    assert create_calls == 2
    assert deleted_jobs == ["manual_conversation_compression:finished-job"]
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["background_job_id"] == "manual_conversation_compression:racing-job"
