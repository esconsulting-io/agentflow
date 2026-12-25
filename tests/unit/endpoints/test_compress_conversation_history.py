import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec

from fastapi import HTTPException, Request
import pytest

from agentflow_core.agents import conversation_system_prompts
from agentflow_core.app.endpoints import conversation_compression as exec_mod, conversation_compression_jobs as jobs_mod
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.executable import EventType
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _serve_history(monkeypatch: pytest.MonkeyPatch, rebuild_history) -> None:  # noqa: ANN001
    """Serve the conversation's stored history; the endpoint reads it through the history rebuilder."""
    monkeypatch.setattr(history_rebuilder, "rebuild", rebuild_history)


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


@pytest.fixture(autouse=True)
def _ordinary_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep compression endpoint tests independent of the Agent Lab lookup."""
    monkeypatch.setattr(
        exec_mod.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_type="user_chat")),
    )
    # No stored root system prompt: the handoff request carries no system messages. The autospec keeps the
    # endpoint's call honest against the real signature.
    monkeypatch.setattr(
        exec_mod,
        "load_latest_root_system_prompt",
        create_autospec(conversation_system_prompts.load_latest_root_system_prompt, return_value=None),
    )
    monkeypatch.setattr(
        exec_mod,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": False}),
    )
    monkeypatch.setattr(exec_mod, "core_memory_withdrawal_revision", AsyncMock(return_value="disabled"))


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


def test_conversation_compression_result_succeeds_when_concurrent_refresh_advances_summary():
    """A racing background refresh that rewrites ``summary_text`` between the
    prune and the checkpoint re-read must not flip a valid compaction to
    ``failed``. Success is judged on monotonic ``covered_until_seq`` advancement,
    not summary-text string equality."""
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
        # Re-read checkpoint reflects a concurrent refresh: summary_text differs
        # from this prune's summary, but coverage advanced past the prior seq.
        checkpoint={
            "summary_text": "Refreshed-by-another-writer summary",
            "covered_until_seq": 4,
            "updated_at": "2026-05-07T00:00:01+00:00",
        },
        prior_covered_until_seq=1,
    )

    assert result["status"] == "summarized"
    assert result["summary_created"] is True
    assert result["summary_text"] == "Fresh summary"
    assert result["checkpoint_persisted"] is True
    assert result["checkpoint_covered_until_seq"] == 4
    assert "message" not in result


def test_conversation_compression_result_succeeds_when_checkpoint_already_covers_body():
    """An idempotent manual re-click over an already-covered conversation is a
    success, not a failure.

    The checkpoint already covers the body (``covered_until_seq`` equals the
    pre-compaction snapshot), so ``compact_history`` reuses it and
    re-prepends its summary without advancing coverage. A durable summary that
    covers the compacted body is present — this must report ``summarized``.
    This is why the coverage check is ``>=`` and not ``>``: equality means
    "already durably summarized", not "lost the race with nothing persisted".
    """
    result = jobs_mod.conversation_compression_result(
        conversation_id="conv-manual",
        original_message_count=4,
        pruned=[
            {
                "role": "user",
                "content": "<system_events><conversation_summary>Existing</conversation_summary></system_events>",
            },
            {"role": "user", "content": "u2"},
        ],
        checkpoint={
            "summary_text": "Existing",
            "covered_until_seq": 3,
            "updated_at": "2026-05-07T00:00:00+00:00",
        },
        prior_covered_until_seq=3,
    )

    assert result["status"] == "summarized"
    assert result["checkpoint_persisted"] is True
    assert result["checkpoint_covered_until_seq"] == 3
    assert "message" not in result


def test_conversation_compression_result_fails_when_no_checkpoint_persisted():
    """A summary in the pruned history with no durable checkpoint at all is a
    genuine persistence failure, not a coverage-advancement false positive."""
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
        checkpoint=None,
        prior_covered_until_seq=1,
    )

    assert result["status"] == "failed"
    assert result["summary_created"] is True
    assert result["checkpoint_persisted"] is False
    assert "could not be saved" in result["message"]


async def test_compress_endpoint_hands_long_summary_to_background(monkeypatch):
    async def _allow_access(conversation_id: str, user_id: str, **kwargs) -> None:
        assert conversation_id == "conv-manual"
        assert user_id == canonical_test_user_id("auth0|test")
        assert kwargs.get("required_access_level") == "editor"

    async def _get_agent_by_id(agent_id: str):
        assert agent_id == "MainAgent"
        config = SimpleNamespace(
            keep_messages=30,
            llm_config={"model": "openai/gpt-5.4"},
            memory_policy=MemoryPolicy(),
        )
        return SimpleNamespace(
            config=config,
            _db_agent_id=None,
            llm_service=object(),
            memory_manager=SimpleNamespace(
                compact_history=_slow_manage, count_outbound_context_tokens=AsyncMock(return_value=0)
            ),
        )

    async def _rebuild_history(
        conversation_id: str,
        parent_call_id: str | None = None,
    ):
        assert conversation_id == "conv-manual"
        assert parent_call_id is None
        return [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "u1", SEQ_KEY: 1},
            {"role": "assistant", "content": "a1", SEQ_KEY: 2},
            {"role": "user", "content": "u2", SEQ_KEY: 3},
        ]

    async def _resolve_tenant_model(tenant_id, model, **kwargs):  # noqa: ANN001
        assert tenant_id == "test-tenant"
        assert model == "openai/gpt-5.4"
        assert kwargs["allow_fallback"] is True
        assert kwargs["principal"] is not None
        return SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))

    release_summary = asyncio.Event()
    captured_kwargs: dict = {}

    async def _slow_manage(history, **kwargs):  # noqa: ANN001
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

    async def _try_acquire_sse_slot(*, tenant_id: str, user_id: str):
        assert tenant_id == "test-tenant"
        assert user_id == canonical_test_user_id("auth0|test")
        return Mock()

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    created_jobs: list[tuple[tuple, dict]] = []
    saved_results: list[tuple[str, list[dict]]] = []
    completed_jobs: list[str] = []
    failed_jobs: list[tuple[str, str]] = []

    async def _create_job(*args, **kwargs):
        created_jobs.append((args, kwargs))
        return make_batch_job_ownership(args[0])

    async def _delete_job(_job_id: str):
        raise AssertionError("No terminal job should be deleted in this path")

    async def _save_results(ownership: SimpleNamespace, records: list[dict]) -> None:
        saved_results.append((ownership.job_id, records))

    async def _mark_completed(ownership: SimpleNamespace) -> None:
        completed_jobs.append(ownership.job_id)

    async def _mark_failed(ownership: SimpleNamespace, message: str) -> None:
        failed_jobs.append((ownership.job_id, message))

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(exec_mod, "resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_completed", _mark_completed)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)
    _serve_history(monkeypatch, _rebuild_history)
    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(exec_mod, "MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(exec_mod, "MANUAL_COMPRESSION_MAX_WAIT_SECONDS", 0.02)

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        _request(),
        id="MainAgent",
        conversation_id="conv-manual",
        current_user=current_user,
    )
    events = [event async for event in stream]

    release_summary.set()
    await asyncio.sleep(0.05)

    assert captured_kwargs["trigger_reason"] == "manual"
    assert captured_kwargs["request"].model == "openai/gpt-5.4-mini"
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
    create_args, _ = created_jobs[0]
    assert create_args[1] == canonical_test_user_id("auth0|test")
    assert create_args[2] == [{"conversation_id": "conv-manual", "agent_id": "MainAgent"}]
    assert create_args[3].operation == jobs_mod.MANUAL_COMPRESSION_JOB_OPERATION
    assert create_args[3].idempotency_key == "conversation_compression:conv-manual"
    assert create_args[3].config["managed_by"] == jobs_mod.SELF_MANAGED_JOB_MARKER
    assert completed_jobs == [terminal.content["result"]["background_job_id"]]
    assert saved_results[0][0] == terminal.content["result"]["background_job_id"]
    assert saved_results[0][1][0]["success"] is True
    assert saved_results[0][1][0]["result"]["summary_text"] == "Manual summary"
    assert failed_jobs == []


async def test_compress_endpoint_rejects_duplicate_summary_before_stream(monkeypatch):
    async def _allow_access(conversation_id: str, user_id: str, **kwargs) -> None:
        assert conversation_id == "conv-manual"
        assert user_id == canonical_test_user_id("auth0|test")
        assert kwargs.get("required_access_level") == "editor"

    async def _find_job_by_idempotency_key(**_kwargs):
        return {"id": "manual_conversation_compression:existing-job", "status": "processing"}

    async def _create_job(*_args, **_kwargs):
        raise jobs_mod.BatchJobAlreadyExists("existing")

    async def _unexpected_sse_slot(**_kwargs) -> bool:
        raise AssertionError("SSE slot should not be acquired for a duplicate summary request")

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _unexpected_sse_slot)

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    with pytest.raises(HTTPException) as exc_info:
        await exec_mod.compress_conversation_history(
            _request(),
            id="MainAgent",
            conversation_id="conv-manual",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 409
    assert "already running" in exc_info.value.details["message"]
    assert exc_info.value.details["background_job_id"] == "manual_conversation_compression:existing-job"


async def test_compress_endpoint_rejects_historical_agent_lab_lane_before_job_creation(monkeypatch):
    async def _allow_access(_conversation_id: str, _user_id: str, **_kwargs) -> None:
        return None

    lane = SimpleNamespace(
        id="lane-history",
        origin_type="agent_lab",
        metadata={"agent_lab": {"record_type": "lane", "session_id": "lab-history"}},
    )
    guard = AsyncMock(
        side_effect=HTTPException(
            status_code=409,
            detail="Agent Lab session is read-only because these targets are no longer available: Removed target",
        )
    )
    prepare_job = AsyncMock()

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod.ConversationService, "get_conversation", AsyncMock(return_value=lane))
    monkeypatch.setattr("agentflow_core.app.agent_lab_sessions.require_writable_agent_lab_conversation", guard)
    monkeypatch.setattr(exec_mod, "prepare_manual_compression_job", prepare_job)

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    with pytest.raises(HTTPException) as exc_info:
        await exec_mod.compress_conversation_history(
            _request(),
            id="MainAgent",
            conversation_id="lane-history",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 409
    guard.assert_awaited_once_with(lane)
    prepare_job.assert_not_awaited()


async def test_compress_endpoint_marks_background_job_failed_when_stream_setup_fails(monkeypatch):
    async def _allow_access(_conversation_id: str, _user_id: str, **_kwargs) -> None:
        return None

    async def _try_acquire_sse_slot(**_kwargs):
        return Mock()

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    async def _create_job(*args, **_kwargs):
        return make_batch_job_ownership(args[0])

    async def _get_agent_by_id(_agent_id: str):
        raise RuntimeError("agent unavailable")

    saved_results: list[tuple[str, list[dict]]] = []
    failed_jobs: list[tuple[str, str]] = []

    async def _save_results(ownership: SimpleNamespace, records: list[dict]) -> None:
        saved_results.append((ownership.job_id, records))

    async def _mark_failed(ownership: SimpleNamespace, message: str) -> None:
        failed_jobs.append((ownership.job_id, message))

    async def _mark_completed(_job_id: str) -> None:
        raise AssertionError("Failed setup must not complete the background job")

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_completed", _mark_completed)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        _request(),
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
            keep_messages=30,
            llm_config={"model": "openai/gpt-5.4"},
            memory_policy=MemoryPolicy(),
        )
        return SimpleNamespace(
            config=config,
            _db_agent_id=None,
            llm_service=object(),
            memory_manager=SimpleNamespace(
                compact_history=_raise_manage, count_outbound_context_tokens=AsyncMock(return_value=0)
            ),
        )

    async def _rebuild_history(
        _conversation_id: str,
        parent_call_id: str | None = None,
    ):
        assert parent_call_id is None
        return [{"role": "user", "content": "hello", SEQ_KEY: 1}]

    async def _raise_manage(_history, **_kwargs):  # noqa: ANN001
        raise RuntimeError("summary failed")

    async def _resolve_tenant_model(tenant_id, model, **kwargs):  # noqa: ANN001
        assert tenant_id == "test-tenant"
        assert model == "openai/gpt-5.4"
        assert kwargs["allow_fallback"] is True
        assert kwargs["principal"] is not None
        return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))

    async def _get_checkpoint(_conversation_id: str):
        return None

    async def _try_acquire_sse_slot(**_kwargs):
        return Mock()

    async def _find_job_by_idempotency_key(**_kwargs):
        return None

    async def _create_job(*args, **_kwargs):
        return make_batch_job_ownership(args[0])

    failed_job_attempts: list[tuple[str, str]] = []

    async def _fail_manual_compression_job(ownership: SimpleNamespace, exc: BaseException) -> None:
        failed_job_attempts.append((ownership.job_id, str(exc)))
        raise marker_failure_type(marker_failure_message)

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(exec_mod, "resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr(exec_mod, "fail_manual_compression_job", _fail_manual_compression_job)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)
    _serve_history(monkeypatch, _rebuild_history)
    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    stream = await exec_mod.compress_conversation_history(
        _request(),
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


async def test_fail_manual_compression_job_best_effort_suppresses_cancelled_error(monkeypatch):
    ownership = make_batch_job_ownership("manual_conversation_compression:job")

    async def _fail_manual_compression_job(claim: BatchJobOwnership, _exc: BaseException) -> None:
        assert claim is ownership
        raise asyncio.CancelledError("job store cancelled")

    monkeypatch.setattr(jobs_mod, "fail_manual_compression_job", _fail_manual_compression_job)

    await jobs_mod.fail_manual_compression_job_best_effort(ownership, RuntimeError("boom"))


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
        return make_batch_job_ownership(_args[0])

    async def _try_acquire_sse_slot(**_kwargs):
        call_order.append("sse_slot")
        return None

    async def _save_results(ownership: SimpleNamespace, records: list[dict]) -> None:
        saved_results.append((ownership.job_id, records))

    async def _mark_failed(ownership: SimpleNamespace, message: str) -> None:
        failed_jobs.append((ownership.job_id, message))

    monkeypatch.setattr(exec_mod, "require_conversation_access", _allow_access)
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", _try_acquire_sse_slot)
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _save_results)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)

    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test-tenant",
    )

    with pytest.raises(HTTPException) as exc_info:
        await exec_mod.compress_conversation_history(
            _request(),
            id="MainAgent",
            conversation_id="conv-manual",
            current_user=current_user,
        )

    assert exc_info.value.status_code == 503
    assert call_order == ["create_job", "sse_slot"]
    assert saved_results[0][1][0]["success"] is False
    assert "Server at streaming capacity" in saved_results[0][1][0]["error"]
    assert failed_jobs == [(saved_results[0][0], "Server at streaming capacity")]


async def test_prepare_manual_compression_job_maps_create_race_to_existing_job(monkeypatch):
    async def _find_job_by_idempotency_key(**_kwargs):
        return {"id": "manual_conversation_compression:existing-job", "status": "processing"}

    async def _create_job(*_args, **_kwargs):
        raise jobs_mod.BatchJobAlreadyExists("duplicate background job")

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)

    with pytest.raises(HTTPException) as exc_info:
        await jobs_mod.prepare_manual_compression_job(
            job_id="manual_conversation_compression:new-job",
            tenant_id="test-tenant",
            user_id=canonical_test_user_id("auth0|test"),
            conversation_id="conv-manual",
            agent_id="MainAgent",
        )

    assert exc_info.value.status_code == 409
    assert "already running" in exc_info.value.details["message"]
    assert exc_info.value.details["background_job_id"] == "manual_conversation_compression:existing-job"


@pytest.mark.parametrize("deletion", ["deleted", "protected_writes", "requeued"])
async def test_prepare_manual_compression_job_retries_after_terminal_create_race(monkeypatch, deletion):
    create_calls = 0
    deleted_jobs: list[str] = []

    async def _find_job_by_idempotency_key(**_kwargs):
        return {"id": "manual_conversation_compression:finished-job", "status": "completed"}

    async def _create_job(*_args, **_kwargs):
        nonlocal create_calls
        create_calls += 1
        if create_calls == 1:
            raise jobs_mod.BatchJobAlreadyExists("duplicate background job")
        return make_batch_job_ownership(_args[0])

    async def _delete_job(job_id: str):
        deleted_jobs.append(job_id)
        if deletion != "deleted":
            raise jobs_mod.BatchJobDeletionConflict(
                "Job has pending or invalid protected writes; deletion is blocked"
                if deletion == "protected_writes"
                else "Cancel the batch before deleting it"
            )

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)

    request = jobs_mod.prepare_manual_compression_job(
        job_id="manual_conversation_compression:new-job",
        tenant_id="test-tenant",
        user_id=canonical_test_user_id("auth0|test"),
        conversation_id="conv-manual",
        agent_id="MainAgent",
    )
    if deletion == "deleted":
        await request
    else:
        with pytest.raises(HTTPException) as exc_info:
            await request
        assert exc_info.value.status_code == 409
        assert "cannot yet be replaced" in exc_info.value.details["message"]
        assert exc_info.value.details["background_job_id"] == "manual_conversation_compression:finished-job"
    assert create_calls == (2 if deletion == "deleted" else 1)
    assert deleted_jobs == ["manual_conversation_compression:finished-job"]


async def test_prepare_manual_compression_job_maps_retry_create_race_to_existing_job(monkeypatch):
    find_calls = 0
    create_calls = 0
    deleted_jobs: list[str] = []

    async def _find_job_by_idempotency_key(**_kwargs):
        nonlocal find_calls
        find_calls += 1
        if find_calls == 1:
            return {"id": "manual_conversation_compression:finished-job", "status": "completed"}
        return {"id": "manual_conversation_compression:racing-job", "status": "processing"}

    async def _create_job(*_args, **_kwargs):
        nonlocal create_calls
        create_calls += 1
        raise jobs_mod.BatchJobAlreadyExists("duplicate background job")

    async def _delete_job(job_id: str):
        deleted_jobs.append(job_id)

    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", _find_job_by_idempotency_key)
    monkeypatch.setattr(jobs_mod, "create_claimed_job", _create_job)
    monkeypatch.setattr(jobs_mod, "delete_job", _delete_job)

    with pytest.raises(HTTPException) as exc_info:
        await jobs_mod.prepare_manual_compression_job(
            job_id="manual_conversation_compression:new-job",
            tenant_id="test-tenant",
            user_id=canonical_test_user_id("auth0|test"),
            conversation_id="conv-manual",
            agent_id="MainAgent",
        )

    assert create_calls == 2
    assert deleted_jobs == ["manual_conversation_compression:finished-job"]
    assert exc_info.value.status_code == 409
    assert exc_info.value.details["background_job_id"] == "manual_conversation_compression:racing-job"


async def test_manual_compaction_loads_the_stored_prompt_under_the_runs_memory_policy(monkeypatch):
    """Fails when manual compaction calls ``load_latest_root_system_prompt`` without the memory policy and
    withdrawal revision a turn of this user and agent would use: the call raises TypeError and every manual
    compaction fails."""
    user_id = canonical_test_user_id("auth0|test")
    current_user = authenticated_principal_fixture(user_id=user_id, email="test@example.com", tenant_name="test-tenant")
    agent_policy = MemoryPolicy(archival_auto_recall=True)
    load_prompt = create_autospec(conversation_system_prompts.load_latest_root_system_prompt, return_value=None)
    withdrawal = AsyncMock(return_value="rev-7")
    compact_history = AsyncMock(
        return_value=[
            {
                "role": "user",
                "content": "<system_events><conversation_summary>Manual summary</conversation_summary></system_events>",
            },
            {"role": "user", "content": "u2"},
        ]
    )

    async def _get_agent_by_id(_agent_id: str):
        return SimpleNamespace(
            config=SimpleNamespace(
                keep_messages=30, llm_config={"model": "openai/gpt-5.4"}, memory_policy=agent_policy
            ),
            _db_agent_id="agent-db-id",
            memory_manager=SimpleNamespace(
                compact_history=compact_history, count_outbound_context_tokens=AsyncMock(return_value=0)
            ),
        )

    async def _rebuild_history(conversation_id: str, parent_call_id: str | None = None):
        return [{"role": "user", "content": "u1", SEQ_KEY: 1}, {"role": "user", "content": "u2", SEQ_KEY: 2}]

    checkpoints = iter([None, {"summary_text": "Manual summary", "covered_until_seq": 1}])

    async def _get_checkpoint(_conversation_id: str):
        return next(checkpoints)

    failed_jobs: list[str] = []

    async def _mark_failed(ownership: SimpleNamespace, message: str) -> None:
        failed_jobs.append(message)

    async def _noop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(exec_mod, "load_latest_root_system_prompt", load_prompt)
    monkeypatch.setattr(exec_mod, "core_memory_withdrawal_revision", withdrawal)
    monkeypatch.setattr(
        exec_mod,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": False}),
    )
    monkeypatch.setattr(exec_mod, "require_conversation_access", _noop)
    monkeypatch.setattr(exec_mod, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(
        exec_mod,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))),
    )
    monkeypatch.setattr("agentflow_core.streaming.capacity.try_acquire_sse_slot", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(jobs_mod, "find_job_by_idempotency_key", AsyncMock(return_value=None))
    monkeypatch.setattr(
        jobs_mod,
        "create_claimed_job",
        AsyncMock(side_effect=lambda *args, **_kwargs: make_batch_job_ownership(args[0])),
    )
    monkeypatch.setattr(jobs_mod, "save_batch_job_results", _noop)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_completed", _noop)
    monkeypatch.setattr(jobs_mod, "mark_batch_job_failed", _mark_failed)
    monkeypatch.setattr(exec_mod, "create_sse_response", lambda event_generator, **_kwargs: event_generator)
    _serve_history(monkeypatch, _rebuild_history)
    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))

    stream = await exec_mod.compress_conversation_history(
        _request(), id="MainAgent", conversation_id="conv-manual", current_user=current_user
    )
    events = [event async for event in stream]

    assert failed_jobs == []
    assert events[-1].type == EventType.END
    compact_history.assert_awaited_once()
    load_prompt.assert_awaited_once()
    kwargs = load_prompt.await_args.kwargs
    assert kwargs["user_id"] == user_id
    assert kwargs["memory_policy"].archival_auto_recall is True
    assert kwargs["withdrawal_revision"] == "rev-7"
    withdrawal.assert_awaited_once_with(user_id=user_id, agent_id="agent-db-id", policy=kwargs["memory_policy"])
