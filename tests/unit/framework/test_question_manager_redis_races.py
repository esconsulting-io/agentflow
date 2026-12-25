"""Regression coverage for QuestionManager cross-worker Redis paths.

These tests stub `get_shared_redis` with a tiny in-memory dict-backed fake.
We are exercising QuestionManager's branch logic, not Redis itself, so a
narrow fake is sufficient and avoids spinning up a real Redis container.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from agentflow_core.chat_runs import question_manager as question_manager_module
from agentflow_core.chat_runs.question_manager import QuestionManager
from agentflow_core.models.question_models import (
    QuestionItem,
    QuestionOption,
    QuestionRequest,
    QuestionResponse,
)

pytestmark = [pytest.mark.asyncio]


class _FakeRedis:
    """Minimal Redis stand-in covering only the QuestionManager surface."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expires_at: dict[str, float] = {}
        self.now = 0.0
        self.request_written = asyncio.Event()

    async def get(self, key: str) -> str | None:
        if key in self.expires_at and self.expires_at[key] <= self.now:
            await self.delete(key)
        return self.store.get(key)

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.store[key] = value
        self.expires_at[key] = self.now + ttl
        if key.startswith("agentflow:question:request:"):
            self.request_written.set()

    async def ttl(self, key: str) -> int:
        if await self.get(key) is None:
            return -2
        if key not in self.expires_at:
            return -1
        return int(self.expires_at[key] - self.now)

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.store:
                self.store.pop(key)
                self.expires_at.pop(key, None)
                removed += 1
        return removed


def _build_question_request(*, user_id: str = "owner_user") -> QuestionRequest:
    return QuestionRequest(
        tool_name="ask_question",
        user_id=user_id,
        questions=[
            QuestionItem(
                id="q1",
                prompt="Choose one",
                options=[
                    QuestionOption(id="a", label="A"),
                    QuestionOption(id="b", label="B"),
                ],
            )
        ],
    )


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    redis = _FakeRedis()

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(question_manager_module, "get_shared_redis", _get_shared_redis)
    return redis


@pytest.mark.parametrize("resolution", ["answered", "skipped", "cancelled"])
async def test_default_wait_survives_old_deadline_and_cleans_up(
    fake_redis: _FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
    resolution: str,
):
    """After five minutes, another worker can still answer/skip; cancellation releases all state."""
    real_sleep = asyncio.sleep
    sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def clock_sleep(delay: float) -> None:
        waiter = asyncio.get_running_loop().create_future()
        sleepers.append((fake_redis.now + delay, waiter))
        await waiter

    async def advance(seconds: float) -> None:
        fake_redis.now += seconds
        for deadline, waiter in sleepers:
            if deadline <= fake_redis.now and not waiter.done():
                waiter.set_result(None)
        # Drain ready callbacks without waiting on real elapsed time.
        for _ in range(10):
            await real_sleep(0)

    monkeypatch.setattr(question_manager_module.asyncio, "sleep", clock_sleep)
    monkeypatch.setattr(question_manager_module, "monotonic", lambda: fake_redis.now)
    owner = QuestionManager()
    responder = QuestionManager()
    request = _build_question_request()
    future = owner.register_request(request)
    poller = owner._pending_questions[request.id].redis_task
    try:
        await asyncio.wait_for(fake_redis.request_written.wait(), timeout=1)
        await advance(301)
        assert not future.done()
        await advance(301)
        assert not future.done()

        if resolution == "cancelled":
            assert await owner.cancel_request(request.id) is True
            assert future.cancelled()
        else:
            skipped = resolution == "skipped"
            answers = {} if skipped else {"q1": "b"}
            assert (
                await responder.respond_to_question(
                    request_id=request.id,
                    responder="owner_user",
                    answers=answers,
                    skipped=skipped,
                )
                is True
            )
            await advance(1)
            response = await asyncio.wait_for(future, timeout=1)
            assert response.answers == answers
            assert response.skipped is skipped
            assert response.timed_out is False
        assert request.id not in owner._pending_questions
        assert poller.done()
        assert fake_redis.store == {}
    finally:
        await owner.cancel_request(request.id)


async def test_timeout_prefers_redis_response_when_landing_at_deadline(
    fake_redis: _FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
):
    """Bugbot regression: a cross-worker answer mirrored to Redis just before the
    deadline must beat the timeout resolution rather than be lost to it."""
    manager = QuestionManager()
    request = _build_question_request()

    async def _disable_poller(**_kwargs) -> None:
        return None

    monkeypatch.setattr(manager, "_mirror_request_and_poll_response", _disable_poller)

    cross_worker = QuestionResponse(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "a"},
    )
    fake_redis.store[f"agentflow:question:response:{request.id}"] = cross_worker.model_dump_json()

    future = manager.register_request(request, timeout_seconds=0)
    resolved = await future

    assert resolved.timed_out is False
    assert resolved.responder == "owner_user"
    assert resolved.answers == {"q1": "a"}
    assert request.id not in manager._pending_questions


async def test_timeout_falls_back_to_timed_out_when_no_redis_answer(
    fake_redis: _FakeRedis,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
):
    manager = QuestionManager()
    request = _build_question_request()

    async def _disable_poller(**_kwargs) -> None:
        return None

    monkeypatch.setattr(manager, "_mirror_request_and_poll_response", _disable_poller)
    future = manager.register_request(request, timeout_seconds=0)
    resolved = await future

    assert resolved.timed_out is True
    assert resolved.responder == "system"
    assert request.id not in manager._pending_questions


async def test_respond_via_redis_treats_malformed_request_as_unavailable(fake_redis: _FakeRedis):
    """Bugbot regression: stale / malformed Redis payloads must not bubble out as
    500-class errors — `_respond_via_redis` should log and degrade to "not found"."""
    manager = QuestionManager()
    fake_redis.store["agentflow:question:request:bad-id"] = "not-json{{"

    success = await manager._respond_via_redis(
        request_id="bad-id",
        responder="owner_user",
        answers={"q1": "a"},
    )

    assert success is False


async def test_respond_via_redis_treats_invalid_schema_as_unavailable(fake_redis: _FakeRedis):
    manager = QuestionManager()
    # Valid JSON but missing required QuestionRequest fields — must not raise.
    fake_redis.store["agentflow:question:request:bad-schema"] = json.dumps({"id": "bad-schema"})

    success = await manager._respond_via_redis(
        request_id="bad-schema",
        responder="owner_user",
        answers={"q1": "a"},
    )

    assert success is False


async def test_polling_discards_malformed_response_and_keeps_waiting(
    fake_redis: _FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(question_manager_module, "REDIS_POLL_INTERVAL_SECONDS", 0.001)
    manager = QuestionManager()
    request = _build_question_request()
    future = manager.register_request(request, timeout_seconds=30)
    poller = manager._pending_questions[request.id].redis_task
    response_key = f"agentflow:question:response:{request.id}"
    fake_redis.store[response_key] = "not-json{{"

    try:
        for _ in range(20):
            if response_key not in fake_redis.store:
                break
            await asyncio.sleep(0.001)

        assert not future.done()
        assert response_key not in fake_redis.store

        fake_redis.store[response_key] = QuestionResponse(
            request_id=request.id,
            responder="owner_user",
            answers={"q1": "b"},
        ).model_dump_json()

        resolved = await asyncio.wait_for(future, timeout=1)
        assert resolved.answers == {"q1": "b"}
        await asyncio.wait_for(poller, timeout=1)
    finally:
        if not poller.done():
            poller.cancel()


async def test_cancelled_timeout_task_cleans_entire_pending_state(fake_redis: _FakeRedis):
    """Loop shutdown cancellation cannot strand the future or Redis poller."""
    manager = QuestionManager()
    request = _build_question_request()
    future = manager.register_request(request, timeout_seconds=30)
    state = manager._pending_questions[request.id]

    state.timeout_task.cancel()
    await asyncio.gather(state.timeout_task, return_exceptions=True)

    assert request.id not in manager._pending_questions
    assert future.cancelled()
    assert state.timeout_task.done()
    assert state.redis_task.done()


async def test_response_cleanup_is_idempotent_and_leaves_no_owned_tasks(fake_redis: _FakeRedis):
    manager = QuestionManager()
    request = _build_question_request()
    future = manager.register_request(request, timeout_seconds=30)
    state = manager._pending_questions[request.id]

    accepted = await manager.respond_to_question(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "a"},
    )
    duplicate = await manager.respond_to_question(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "b"},
    )
    repeated_cleanup = await manager._cleanup_request(state)

    assert accepted is True
    assert duplicate is False
    assert repeated_cleanup is False
    assert future.result().answers == {"q1": "a"}
    assert request.id not in manager._pending_questions
    assert state.timeout_task.done()
    assert state.redis_task.done()


async def test_duplicate_registration_preserves_original_complete_state(fake_redis: _FakeRedis):
    manager = QuestionManager()
    request = _build_question_request()
    future = manager.register_request(request, timeout_seconds=30)
    state = manager._pending_questions[request.id]

    try:
        with pytest.raises(ValueError, match="already pending"):
            manager.register_request(request, timeout_seconds=30)

        assert manager._pending_questions[request.id] is state
        assert state.request is request
        assert state.response_future is future
        assert not state.timeout_task.done()
        assert not state.redis_task.done()
    finally:
        await manager.cancel_request(request.id)


async def test_late_response_after_timeout_is_rejected_without_owned_tasks(fake_redis: _FakeRedis):
    manager = QuestionManager()
    request = _build_question_request()
    future = manager.register_request(request, timeout_seconds=0)
    state = manager._pending_questions[request.id]

    response = await future
    late_response = await manager.respond_to_question(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "a"},
    )

    assert response.timed_out is True
    assert late_response is False
    assert request.id not in manager._pending_questions
    assert state.timeout_task.done()
    assert state.timeout_task.cancelled() is False
    assert state.redis_task.done()


async def test_response_wins_while_timeout_is_peeking_without_orphans(
    fake_redis: _FakeRedis,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
):
    manager = QuestionManager()
    request = _build_question_request()
    timeout_is_peeking = asyncio.Event()

    async def _blocked_peek(_request_id: str) -> QuestionResponse | None:
        timeout_is_peeking.set()
        await asyncio.Future()

    monkeypatch.setattr(manager, "_peek_redis_response", _blocked_peek)
    future = manager.register_request(request, timeout_seconds=0)
    state = manager._pending_questions[request.id]
    await timeout_is_peeking.wait()

    accepted = await manager.respond_to_question(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "b"},
    )

    assert accepted is True
    assert future.result().answers == {"q1": "b"}
    assert request.id not in manager._pending_questions
    # The winning response cancels the timeout task, and that cancellation ends it.
    assert state.timeout_task.cancelled()
    assert state.redis_task.done()
