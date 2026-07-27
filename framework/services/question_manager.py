"""
Question manager for structured ask_question workflows.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from threading import Lock
from weakref import WeakKeyDictionary

from framework.logging.enhanced_logger import get_logger
from framework.models.question_models import QuestionPermissionError, QuestionRequest, QuestionResponse
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()

DEFAULT_QUESTION_TIMEOUT_SECONDS = int(os.getenv("QUESTION_TIMEOUT_SECONDS", "300"))
_REDIS_REQUEST_PREFIX = "agentflow:question:request:"
_REDIS_RESPONSE_PREFIX = "agentflow:question:response:"
_REDIS_POLL_INTERVAL_SECONDS = float(os.getenv("QUESTION_REDIS_POLL_INTERVAL_SECONDS", "0.5"))


class QuestionManager:
    """Coordinate pending question requests.

    The active waiter is an in-process Future because the tool invocation is
    paused inside one worker. When Redis is configured, pending requests and
    responses are mirrored there so a response accepted by another worker can
    wake the original waiter. Without Redis, cross-worker responses fail closed
    as "not found" instead of being guessed or marked answered.
    """

    def __init__(self):
        self.pending_requests: dict[str, QuestionRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        self.redis_tasks: dict[str, asyncio.Task] = {}
        logger.debug("QuestionManager initialized")

    def register_request(
        self,
        request: QuestionRequest,
        timeout_seconds: int | None = None,
    ) -> asyncio.Future:
        """Register a pending request and return the response future."""
        self.pending_requests[request.id] = request
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.response_futures[request.id] = future
        effective_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_QUESTION_TIMEOUT_SECONDS
        self.timeout_tasks[request.id] = asyncio.create_task(
            self._handle_request_timeout(request.id, effective_timeout)
        )
        self.redis_tasks[request.id] = asyncio.create_task(
            self._mirror_request_and_poll_response(request, effective_timeout)
        )
        return future

    async def respond_to_question(
        self,
        *,
        request_id: str,
        responder: str,
        answers: dict[str, str | list[str]],
        skipped: bool = False,
    ) -> bool:
        """Resolve a pending question request with answers, or mark it skipped.

        ``skipped=True`` is for continuing the conversation without answering
        (empty answers). The public respond API must leave ``skipped=False`` so
        empty payloads are rejected.
        """
        request = self.pending_requests.get(request_id)
        future = self.response_futures.get(request_id)
        if request is None or future is None:
            return await self._respond_via_redis(
                request_id=request_id,
                responder=responder,
                answers=answers,
                skipped=skipped,
            )
        if request.user_id and responder != request.user_id:
            raise QuestionPermissionError(responder, request_id)

        if skipped:
            if answers:
                raise ValueError("skipped responses must not include answers")
            normalized_answers: dict[str, str | list[str]] = {}
        else:
            normalized_answers = self._validate_answers(request, answers)

        if future.done():
            logger.info(
                f"Ignoring late answer for resolved question {request_id} from {responder}",
            )
            await self._cleanup_request(request_id)
            return False

        try:
            future.set_result(
                QuestionResponse(
                    request_id=request_id,
                    responder=responder,
                    answers=normalized_answers,
                    skipped=skipped,
                )
            )
        except asyncio.InvalidStateError:
            logger.info(
                f"Question {request_id} future already resolved (concurrent response race) from {responder}",
            )
            await self._cleanup_request(request_id)
            return False
        if skipped:
            logger.info(f"Question {request_id} skipped by {responder}")
        else:
            logger.info(f"Question {request_id} answered by {responder}")
        await self._cleanup_request(request_id)
        return True

    async def cancel_request(self, request_id: str) -> bool:
        """Cancel and cleanup a pending request."""
        future = self.response_futures.get(request_id)
        if future is None:
            return False
        if not future.done():
            future.cancel()
        await self._cleanup_request(request_id)
        return True

    async def _handle_request_timeout(self, request_id: str, timeout_seconds: int) -> None:
        """Resolve a question request with a timeout response after the given duration."""
        try:
            await asyncio.sleep(timeout_seconds)
            future = self.response_futures.get(request_id)
            if future and not future.done():
                # Redis-mirrored answers are polled on an interval. A response
                # that lands between the last poll and the timeout deadline
                # would otherwise be lost — peek the response key one more
                # time so the cross-worker answer wins the race instead of
                # being clobbered by the timeout.
                redis_response = await self._peek_redis_response(request_id)
                resolution = redis_response or QuestionResponse(
                    request_id=request_id,
                    responder="system",
                    answers={},
                    timed_out=True,
                )
                try:
                    future.set_result(resolution)
                    if redis_response is not None:
                        logger.info(
                            f"Question {request_id} answered via Redis at timeout boundary "
                            f"by {redis_response.responder}",
                        )
                    else:
                        logger.warning(f"Question {request_id} timed out after {timeout_seconds}s")
                except asyncio.InvalidStateError:
                    logger.info(f"Question {request_id} future already resolved (concurrent response race)")
            await self._cleanup_request(request_id)
        except asyncio.CancelledError:
            pass

    async def _peek_redis_response(self, request_id: str) -> QuestionResponse | None:
        """Best-effort read of a mirrored cross-worker response, used to resolve timeout races."""
        redis = await get_shared_redis()
        if redis is None:
            return None
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request_id}"
        try:
            raw_response = await redis.get(response_key)
        except Exception as e:  # noqa: BLE001 - Redis is optional; fall back to timeout
            logger.warning(f"Failed to peek Redis response for question {request_id} at timeout: {e}")
            return None
        if not raw_response:
            return None
        try:
            return QuestionResponse.model_validate(json.loads(raw_response))
        except Exception as e:  # noqa: BLE001 - malformed payload should not block the timeout path
            logger.warning(f"Failed to decode mirrored response for question {request_id} at timeout: {e}")
            return None

    async def _cleanup_request(self, request_id: str) -> None:
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        redis_task = self.redis_tasks.pop(request_id, None)
        current_task = asyncio.current_task()
        if redis_task and redis_task is not current_task and not redis_task.done():
            redis_task.cancel()
        await self._delete_redis_state(request_id)

    async def _mirror_request_and_poll_response(self, request: QuestionRequest, timeout_seconds: int) -> None:
        """Mirror pending question state in Redis and wake the local future on cross-worker responses."""
        redis = await get_shared_redis()
        if redis is None:
            return

        request_key = f"{_REDIS_REQUEST_PREFIX}{request.id}"
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request.id}"
        try:
            await redis.setex(request_key, max(int(timeout_seconds) + 60, 60), request.model_dump_json())
        except Exception as e:  # noqa: BLE001 - Redis is optional; local futures remain authoritative
            logger.warning(f"Failed to mirror question request {request.id} to Redis: {e}")
            return

        future = self.response_futures.get(request.id)
        while future is not None and not future.done():
            try:
                raw_response = await redis.get(response_key)
                if raw_response:
                    try:
                        response = QuestionResponse.model_validate(json.loads(raw_response))
                    except Exception as e:  # noqa: BLE001 - bad mirrored payload should not kill local waiters
                        logger.warning(f"Discarding malformed Redis response for question {request.id}: {e}")
                        with contextlib.suppress(Exception):
                            await redis.delete(response_key)
                        await asyncio.sleep(_REDIS_POLL_INTERVAL_SECONDS)
                        future = self.response_futures.get(request.id)
                        continue
                    future.set_result(response)
                    logger.info(f"Question {request.id} answered via Redis by {response.responder}")
                    await self._cleanup_request(request.id)
                    return
            except asyncio.InvalidStateError:
                await self._cleanup_request(request.id)
                return
            except Exception as e:  # noqa: BLE001 - Redis outage should not break same-worker questions
                logger.warning(f"Failed polling Redis response for question {request.id}: {e}")
            await asyncio.sleep(_REDIS_POLL_INTERVAL_SECONDS)
            future = self.response_futures.get(request.id)

    async def _respond_via_redis(
        self,
        *,
        request_id: str,
        responder: str,
        answers: dict[str, str | list[str]],
        skipped: bool = False,
    ) -> bool:
        """Persist an answer for a question owned by another worker, if Redis has the pending request."""
        redis = await get_shared_redis()
        if redis is None:
            if _configured_worker_count() > 1:
                logger.warning(
                    f"Question response miss for {request_id}: no local pending request and Redis is unavailable "
                    "for cross-worker question responses."
                )
            return False

        request_key = f"{_REDIS_REQUEST_PREFIX}{request_id}"
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request_id}"
        try:
            raw_request = await redis.get(request_key)
        except Exception as e:  # noqa: BLE001 - response endpoint should degrade to normal 404
            logger.warning(f"Failed to load Redis question request {request_id}: {e}")
            return False
        if not raw_request:
            if _configured_worker_count() > 1:
                logger.warning(
                    f"Question response miss for {request_id}: no local pending request and no Redis mirror."
                )
            return False

        try:
            request = QuestionRequest.model_validate(json.loads(raw_request))
        except Exception as e:  # noqa: BLE001 - stale/malformed payloads degrade to "not found"
            logger.warning(
                f"Discarding malformed Redis question request {request_id}; treating as unavailable: {e}",
            )
            return False
        if request.user_id and responder != request.user_id:
            raise QuestionPermissionError(responder, request_id)

        if skipped:
            if answers:
                raise ValueError("skipped responses must not include answers")
            normalized_answers: dict[str, str | list[str]] = {}
        else:
            normalized_answers = self._validate_answers(request, answers)
        response = QuestionResponse(
            request_id=request_id,
            responder=responder,
            answers=normalized_answers,
            skipped=skipped,
        )
        try:
            ttl = await redis.ttl(request_key)
            ttl_seconds = int(ttl) if isinstance(ttl, int) and ttl > 0 else DEFAULT_QUESTION_TIMEOUT_SECONDS
            await redis.setex(response_key, ttl_seconds, response.model_dump_json())
        except Exception as e:  # noqa: BLE001 - caller should see failure rather than false success
            logger.warning(f"Failed to persist Redis question response {request_id}: {e}")
            return False
        if skipped:
            logger.info(f"Question {request_id} skipped by {responder} via Redis")
        else:
            logger.info(f"Question {request_id} answered by {responder} via Redis")
        return True

    async def _delete_redis_state(self, request_id: str) -> None:
        redis = await get_shared_redis()
        if redis is None:
            return
        try:
            await redis.delete(f"{_REDIS_REQUEST_PREFIX}{request_id}", f"{_REDIS_RESPONSE_PREFIX}{request_id}")
        except Exception as e:  # noqa: BLE001 - cleanup is best effort
            logger.debug(f"Failed to delete Redis question state {request_id}: {e}")

    @staticmethod
    def _validate_answers(
        request: QuestionRequest,
        answers: dict[str, str | list[str]],
    ) -> dict[str, str | list[str]]:
        if not isinstance(answers, dict):
            raise ValueError("answers must be an object")

        if not answers:
            raise ValueError("answers must include at least one question response")

        by_question_id = {question.id: question for question in request.questions}
        normalized: dict[str, str | list[str]] = {}

        unknown_ids = [qid for qid in answers if qid not in by_question_id]
        if unknown_ids:
            raise ValueError(f"Unknown question ids in response: {unknown_ids}")

        for question_id, raw_value in answers.items():
            question = by_question_id[question_id]
            option_ids = {option.id for option in question.options}

            if question.allow_multiple:
                if not isinstance(raw_value, list) or not raw_value:
                    raise ValueError(f"Question '{question_id}' requires a non-empty list of selections")
                selected: list[str] = []
                for raw_item in raw_value:
                    if not isinstance(raw_item, str):
                        raise ValueError(f"Question '{question_id}' contains an invalid selection value")
                    if raw_item in option_ids:
                        selected.append(raw_item)
                        continue
                    item = raw_item.strip()
                    if question.allow_freeform and item:
                        selected.append(item)
                        continue
                    raise ValueError(
                        f"Question '{question_id}' has invalid selection '{item}'. "
                        f"Allowed options: {sorted(option_ids)}"
                    )
                normalized[question_id] = selected
                continue

            if not isinstance(raw_value, str):
                raise ValueError(f"Question '{question_id}' requires a non-empty string answer")
            if raw_value in option_ids:
                normalized[question_id] = raw_value
                continue
            value = raw_value.strip()
            if question.allow_freeform and value:
                normalized[question_id] = value
                continue
            raise ValueError(
                f"Question '{question_id}' has invalid selection '{value}'. Allowed options: {sorted(option_ids)}"
            )

        return normalized


# Fallback singleton for call sites that resolve the manager outside an event loop.
_question_manager: QuestionManager | None = None
_question_managers_by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, QuestionManager] = WeakKeyDictionary()
_question_manager_lock = Lock()
_question_manager_multi_worker_warning_emitted = False


def _configured_worker_count() -> int:
    """Best-effort worker count from common deployment env vars."""
    for key in ("UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS"):
        raw = os.getenv(key)
        if not raw:
            continue
        try:
            parsed = int(raw.strip())
        except ValueError:
            continue
        if parsed > 0:
            return parsed
    return 1


def get_question_manager() -> QuestionManager:
    global _question_manager
    global _question_manager_multi_worker_warning_emitted
    loop: asyncio.AbstractEventLoop | None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    with _question_manager_lock:
        if loop is None:
            if _question_manager is None:
                _question_manager = QuestionManager()
                worker_count = _configured_worker_count()
                if worker_count > 1 and not _question_manager_multi_worker_warning_emitted:
                    logger.warning(
                        f"QuestionManager waiters are process-local; Redis mirroring is used when configured "
                        f"for cross-worker responses (configured_workers={worker_count}).",
                    )
                    _question_manager_multi_worker_warning_emitted = True
            return _question_manager

        manager = _question_managers_by_loop.get(loop)
        if manager is None:
            manager = QuestionManager()
            _question_managers_by_loop[loop] = manager
            worker_count = _configured_worker_count()
            if worker_count > 1 and not _question_manager_multi_worker_warning_emitted:
                logger.warning(
                    f"QuestionManager waiters are process-local; Redis mirroring is used when configured "
                    f"for cross-worker responses (configured_workers={worker_count}).",
                )
                _question_manager_multi_worker_warning_emitted = True
        return manager
