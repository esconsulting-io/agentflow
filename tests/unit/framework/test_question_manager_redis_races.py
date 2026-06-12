"""Regression coverage for QuestionManager cross-worker Redis paths.

These tests stub `get_shared_redis` with a tiny in-memory dict-backed fake.
We are exercising QuestionManager's branch logic, not Redis itself, so a
narrow fake is sufficient and avoids spinning up a real Redis container.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from framework.models.question_models import (
    QuestionItem,
    QuestionOption,
    QuestionRequest,
    QuestionResponse,
)
from framework.services import question_manager as question_manager_module
from framework.services.question_manager import QuestionManager

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _FakeRedis:
    """Minimal Redis stand-in covering only the QuestionManager surface."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.store[key] = value

    async def ttl(self, _key: str) -> int:
        return 60

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.store:
                self.store.pop(key)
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


async def test_timeout_prefers_redis_response_when_landing_at_deadline(fake_redis: _FakeRedis):
    """Bugbot regression: a cross-worker answer mirrored to Redis just before the
    deadline must beat the timeout resolution rather than be lost to it."""
    manager = QuestionManager()
    request = _build_question_request()
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    manager.pending_requests[request.id] = request
    manager.response_futures[request.id] = future

    cross_worker = QuestionResponse(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "a"},
    )
    fake_redis.store[f"agentflow:question:response:{request.id}"] = cross_worker.model_dump_json()

    # Drive the timeout path directly with a near-zero sleep to make the race
    # deterministic — the Redis answer is already present when the timeout
    # resolver fires.
    await manager._handle_request_timeout(request.id, 0)

    assert future.done()
    resolved = future.result()
    assert resolved.timed_out is False
    assert resolved.responder == "owner_user"
    assert resolved.answers == {"q1": "a"}


async def test_timeout_falls_back_to_timed_out_when_no_redis_answer(fake_redis: _FakeRedis):  # noqa: ARG001
    manager = QuestionManager()
    request = _build_question_request()
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    manager.pending_requests[request.id] = request
    manager.response_futures[request.id] = future

    await manager._handle_request_timeout(request.id, 0)

    assert future.done()
    resolved = future.result()
    assert resolved.timed_out is True
    assert resolved.responder == "system"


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
    monkeypatch.setattr(question_manager_module, "_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    manager = QuestionManager()
    request = _build_question_request()
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    manager.pending_requests[request.id] = request
    manager.response_futures[request.id] = future
    response_key = f"agentflow:question:response:{request.id}"
    fake_redis.store[response_key] = "not-json{{"

    poller = asyncio.create_task(manager._mirror_request_and_poll_response(request, timeout_seconds=30))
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
