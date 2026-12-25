"""
Question manager for structured ask_question workflows.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import contextlib
from dataclasses import dataclass
from functools import partial
import json
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from agentflow_core.config.settings import settings
from agentflow_core.models.question_models import (
    QuestionItem,
    QuestionPermissionError,
    QuestionRequest,
    QuestionResponse,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.redis_pool import get_shared_redis

logger = get_logger()

DEFAULT_QUESTION_TIMEOUT_SECONDS = settings.QUESTION_TIMEOUT_SECONDS
_REDIS_REQUEST_PREFIX = "agentflow:question:request:"
_REDIS_RESPONSE_PREFIX = "agentflow:question:response:"
REDIS_POLL_INTERVAL_SECONDS = settings.QUESTION_REDIS_POLL_INTERVAL_SECONDS
_REDIS_UNTIMED_REQUEST_TTL_SECONDS = 600
_REDIS_REQUEST_REFRESH_SECONDS = 60


@dataclass(slots=True)
class _PendingQuestionState:
    """Process-local resources owned by one pending question."""

    request: QuestionRequest
    response_future: asyncio.Future[QuestionResponse]
    timeout_task: asyncio.Task[None] | None
    redis_task: asyncio.Task[None]
    resolution_started: bool = False


class QuestionManager:
    """Coordinate pending question requests.

    The active waiter is an in-process Future because the tool invocation is
    paused inside one worker. When Redis is configured, pending requests and
    responses are mirrored there so a response accepted by another worker can
    wake the original waiter. Without Redis, cross-worker responses fail closed
    as "not found" instead of being guessed or marked answered.
    """

    def __init__(self):
        self._pending_questions: dict[str, _PendingQuestionState] = {}
        logger.debug("QuestionManager initialized")

    def register_request(
        self,
        request: QuestionRequest,
        timeout_seconds: int | None = None,
    ) -> asyncio.Future[QuestionResponse]:
        """Register a pending request; without a configured timeout, wait until resolved or cancelled."""
        if request.id in self._pending_questions:
            raise ValueError(f"Question request '{request.id}' is already pending")

        loop = asyncio.get_running_loop()
        future: asyncio.Future[QuestionResponse] = loop.create_future()
        effective_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_QUESTION_TIMEOUT_SECONDS
        registration_complete = asyncio.Event()
        timeout_task: asyncio.Task[None] | None = None
        try:
            if effective_timeout is not None:
                timeout_task = asyncio.create_task(
                    self._handle_request_timeout(
                        request_id=request.id,
                        response_future=future,
                        registration_complete=registration_complete,
                        timeout_seconds=effective_timeout,
                    )
                )
            redis_task = asyncio.create_task(
                self._mirror_request_and_poll_response(
                    request=request,
                    response_future=future,
                    registration_complete=registration_complete,
                    timeout_seconds=effective_timeout,
                )
            )
        except BaseException:
            future.cancel()
            if timeout_task is not None:
                timeout_task.cancel()
            registration_complete.set()
            raise

        state = _PendingQuestionState(
            request=request,
            response_future=future,
            timeout_task=timeout_task,
            redis_task=redis_task,
        )
        self._pending_questions[request.id] = state
        if timeout_task is not None:
            timeout_task.add_done_callback(partial(self._handle_pending_task_done, state))
        redis_task.add_done_callback(partial(self._handle_pending_task_done, state))
        registration_complete.set()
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

        ``skipped=True`` continues a live blocking request without answering
        (empty answers). Durable non-blocking requests validate their own answers.
        """
        state = self._pending_questions.get(request_id)
        if state is None:
            return await self._respond_via_redis(
                request_id=request_id,
                responder=responder,
                answers=answers,
                skipped=skipped,
            )
        request = state.request
        if request.user_id and responder != request.user_id:
            raise QuestionPermissionError(responder, request_id)

        # Resolve the request before judging the payload: a late answer is
        # "already processed" whether or not it would have been valid.
        if state.response_future.done():
            logger.info(
                f"Ignoring late answer for resolved question {request_id} from {responder}",
            )
            await self._cleanup_request(state)
            return False

        if skipped:
            if answers:
                raise ValueError("skipped responses must not include answers")
            normalized_answers: dict[str, str | list[str]] = {}
        else:
            normalized_answers = validate_question_answers(request.questions, answers)

        response = QuestionResponse(
            request_id=request_id,
            responder=responder,
            answers=normalized_answers,
            skipped=skipped,
        )
        if not await self._resolve_request(state, response):
            logger.info(
                f"Question {request_id} future already resolved (concurrent response race) from {responder}",
            )
            return False
        if skipped:
            logger.info(f"Question {request_id} skipped by {responder}")
        else:
            logger.info(f"Question {request_id} answered by {responder}")
        return True

    async def cancel_request(self, request_id: str) -> bool:
        """Cancel and cleanup a pending request."""
        state = self._pending_questions.get(request_id)
        if state is None:
            return False
        if state.resolution_started:
            return False
        if not state.response_future.done():
            state.response_future.cancel()
        await self._cleanup_request(state)
        return True

    async def _handle_request_timeout(
        self,
        *,
        request_id: str,
        response_future: asyncio.Future[QuestionResponse],
        registration_complete: asyncio.Event,
        timeout_seconds: int,
    ) -> None:
        """Resolve a question request with a timeout response after the given duration."""
        state: _PendingQuestionState | None = None
        try:
            await registration_complete.wait()
            state = self._get_pending_state(request_id, response_future)
            if state is None:
                return
            await asyncio.sleep(timeout_seconds)
            if self._is_pending(state) and not response_future.done():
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
                if await self._resolve_request(state, resolution):
                    if redis_response is not None:
                        logger.info(
                            f"Question {request_id} answered via Redis at timeout boundary "
                            f"by {redis_response.responder}",
                        )
                    else:
                        logger.warning(
                            f"Question {request_id} timed out after {timeout_seconds}s",
                            event="question.timeout",
                            data={"request_id": request_id, "timeout_seconds": timeout_seconds},
                        )
                else:
                    logger.info(f"Question {request_id} future already resolved (concurrent response race)")
            elif state is not None:
                await self._cleanup_request(state)
        except asyncio.CancelledError:
            if state is not None:
                await self._cleanup_request(state)
            raise

    async def _peek_redis_response(self, request_id: str) -> QuestionResponse | None:
        """Best-effort read of a mirrored cross-worker response, used to resolve timeout races."""
        redis = await get_shared_redis()
        if redis is None:
            return None
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request_id}"
        try:
            raw_response = await redis.get(response_key)
        except Exception as e:  # noqa: BLE001 - Redis is optional; fall back to timeout
            logger.warning(
                f"Failed to peek Redis response for question {request_id} at timeout: {redact_text(str(e))}",
                event="question.redis.response_peek_failed",
                exc_info=True,
            )
            return None
        if not raw_response:
            return None
        try:
            return QuestionResponse.model_validate(json.loads(raw_response))
        except Exception as e:  # noqa: BLE001 - malformed payload should not block the timeout path
            logger.warning(
                f"Failed to decode mirrored response for question {request_id} at timeout: {redact_text(str(e))}",
                event="question.redis.response_decode_failed",
                exc_info=True,
            )
            return None

    def _get_pending_state(
        self,
        request_id: str,
        response_future: asyncio.Future[QuestionResponse],
    ) -> _PendingQuestionState | None:
        state = self._pending_questions.get(request_id)
        if state is None or state.response_future is not response_future:
            return None
        return state

    def _is_pending(self, state: _PendingQuestionState) -> bool:
        return self._pending_questions.get(state.request.id) is state

    def _handle_pending_task_done(
        self,
        state: _PendingQuestionState,
        task: asyncio.Task[None],
    ) -> None:
        """Fail closed if an owned task stops before its coroutine can clean up."""
        if not self._is_pending(state) or state.resolution_started:
            return
        if task.cancelled():
            self._detach_pending_state(state, executing_task=task)
            return
        if error := task.exception():
            logger.error(
                f"Question {state.request.id} background task failed: {redact_text(str(error))}",
                event="question.background_task_failed",
            )
            self._detach_pending_state(state, executing_task=task)

    def _detach_pending_state(
        self,
        state: _PendingQuestionState,
        *,
        executing_task: asyncio.Task[None] | None,
    ) -> tuple[bool, list[asyncio.Task[None]]]:
        """Synchronously make one state absent and cancel its remaining resources."""
        if not self._is_pending(state):
            return False, []

        self._pending_questions.pop(state.request.id)
        if not state.response_future.done():
            state.response_future.cancel()
        sibling_tasks = [
            task
            for task in (state.timeout_task, state.redis_task)
            if task is not None and task is not executing_task and not task.done()
        ]
        for task in sibling_tasks:
            task.cancel()
        return True, sibling_tasks

    async def _resolve_request(self, state: _PendingQuestionState, response: QuestionResponse) -> bool:
        """Atomically resolve the current state, then release all resources it owns."""
        if not self._is_pending(state) or state.resolution_started:
            return False
        if state.response_future.done():
            await self._cleanup_request(state)
            return False

        state.resolution_started = True
        current_task = asyncio.current_task()
        sibling_tasks = [
            task
            for task in (state.timeout_task, state.redis_task)
            if task is not None and task is not current_task and not task.done()
        ]
        for task in sibling_tasks:
            task.cancel()

        resolved = False
        try:
            try:
                if sibling_tasks:
                    await asyncio.gather(*sibling_tasks, return_exceptions=True)
            finally:
                await self._delete_redis_state(state.request.id)
        finally:
            if self._is_pending(state):
                self._pending_questions.pop(state.request.id)
            if not state.response_future.done():
                try:
                    state.response_future.set_result(response)
                    resolved = True
                except asyncio.InvalidStateError:
                    pass
        return resolved

    async def _cleanup_request(self, state: _PendingQuestionState) -> bool:
        """Idempotently detach a state and finish its process-local and Redis cleanup."""
        if state.resolution_started:
            return False
        detached, sibling_tasks = self._detach_pending_state(state, executing_task=asyncio.current_task())
        if not detached:
            return False
        try:
            if sibling_tasks:
                await asyncio.gather(*sibling_tasks, return_exceptions=True)
        finally:
            await self._delete_redis_state(state.request.id)
        return True

    async def _mirror_request_and_poll_response(
        self,
        *,
        request: QuestionRequest,
        response_future: asyncio.Future[QuestionResponse],
        registration_complete: asyncio.Event,
        timeout_seconds: int | None,
    ) -> None:
        """Mirror pending question state in Redis and wake the local future on cross-worker responses."""
        state: _PendingQuestionState | None = None
        try:
            await registration_complete.wait()
            state = self._get_pending_state(request.id, response_future)
            if state is None:
                return
            await self._mirror_request_and_poll_response_inner(state, timeout_seconds)
        except asyncio.CancelledError:
            if state is not None:
                await self._cleanup_request(state)
            raise

    async def _mirror_request_and_poll_response_inner(
        self,
        state: _PendingQuestionState,
        timeout_seconds: int | None,
    ) -> None:
        request = state.request
        redis = await get_shared_redis()
        if redis is None:
            return

        request_key = f"{_REDIS_REQUEST_PREFIX}{request.id}"
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request.id}"
        request_ttl = _REDIS_UNTIMED_REQUEST_TTL_SECONDS if timeout_seconds is None else max(timeout_seconds + 60, 60)
        try:
            await redis.setex(request_key, request_ttl, request.model_dump_json())
        except Exception as e:  # noqa: BLE001 - Redis is optional; local futures remain authoritative
            logger.warning(
                f"Failed to mirror question request {request.id} to Redis: {redact_text(str(e))}",
                event="question.redis.request_mirror_failed",
                exc_info=True,
            )
            return

        next_refresh = monotonic() + _REDIS_REQUEST_REFRESH_SECONDS
        while self._is_pending(state) and not state.response_future.done():
            try:
                # Keep active untimed questions answerable without leaking mirrors after a worker crash.
                if timeout_seconds is None and monotonic() >= next_refresh:
                    await redis.setex(request_key, request_ttl, request.model_dump_json())
                    next_refresh = monotonic() + _REDIS_REQUEST_REFRESH_SECONDS
                raw_response = await redis.get(response_key)
                if raw_response:
                    try:
                        response = QuestionResponse.model_validate(json.loads(raw_response))
                    except Exception as e:  # noqa: BLE001 - bad mirrored payload should not kill local waiters
                        logger.warning(
                            f"Discarding malformed Redis response for question {request.id}: {redact_text(str(e))}",
                            event="question.redis.response_malformed",
                            exc_info=True,
                        )
                        with contextlib.suppress(Exception):
                            await redis.delete(response_key)
                        await asyncio.sleep(REDIS_POLL_INTERVAL_SECONDS)
                        continue
                    if await self._resolve_request(state, response):
                        logger.info(f"Question {request.id} answered via Redis by {response.responder}")
                    return
            except Exception as e:  # noqa: BLE001 - Redis outage should not break same-worker questions
                logger.warning(
                    f"Failed polling Redis response for question {request.id}: {redact_text(str(e))}",
                    event="question.redis.response_poll_failed",
                    exc_info=True,
                )
            await asyncio.sleep(REDIS_POLL_INTERVAL_SECONDS)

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
            if settings.http_worker_count > 1:
                logger.warning(
                    f"Question response miss for {request_id}: no local pending request and Redis is unavailable "
                    "for cross-worker question responses.",
                    event="question.response.redis_unavailable",
                )
            return False

        request_key = f"{_REDIS_REQUEST_PREFIX}{request_id}"
        response_key = f"{_REDIS_RESPONSE_PREFIX}{request_id}"
        try:
            raw_request = await redis.get(request_key)
        except Exception as e:  # noqa: BLE001 - response endpoint should degrade to normal 404
            logger.warning(
                f"Failed to load Redis question request {request_id}: {redact_text(str(e))}",
                event="question.redis.request_load_failed",
                exc_info=True,
            )
            return False
        if not raw_request:
            if settings.http_worker_count > 1:
                logger.warning(
                    f"Question response miss for {request_id}: no local pending request and no Redis mirror.",
                    event="question.response.not_found",
                )
            return False

        try:
            request = QuestionRequest.model_validate(json.loads(raw_request))
        except Exception as e:  # noqa: BLE001 - stale/malformed payloads degrade to "not found"
            logger.warning(
                f"Discarding malformed Redis question request {request_id}; treating as unavailable: "
                f"{redact_text(str(e))}",
                event="question.redis.request_malformed",
                exc_info=True,
            )
            return False
        if request.user_id and responder != request.user_id:
            raise QuestionPermissionError(responder, request_id)

        if skipped:
            if answers:
                raise ValueError("skipped responses must not include answers")
            normalized_answers: dict[str, str | list[str]] = {}
        else:
            normalized_answers = validate_question_answers(request.questions, answers)
        response = QuestionResponse(
            request_id=request_id,
            responder=responder,
            answers=normalized_answers,
            skipped=skipped,
        )
        try:
            ttl = await redis.ttl(request_key)
            if ttl < 0:
                return False
            await redis.setex(response_key, max(ttl, 1), response.model_dump_json())
        except Exception as e:  # noqa: BLE001 - caller should see failure rather than false success
            logger.warning(
                f"Failed to persist Redis question response {request_id}: {redact_text(str(e))}",
                event="question.redis.response_persist_failed",
                exc_info=True,
            )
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
            logger.debug(f"Failed to delete Redis question state {request_id}: {redact_text(str(e))}", exc_info=True)


def validate_question_answers(
    questions: Sequence[QuestionItem],
    answers: dict[str, str | list[str]],
) -> dict[str, str | list[str]]:
    """Normalize submitted answers against the asked questions or raise ``ValueError``."""
    if not isinstance(answers, dict):
        raise ValueError("answers must be an object")

    if not answers:
        raise ValueError("answers must include at least one question response")

    by_question_id = {question.id: question for question in questions}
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
                    f"Question '{question_id}' has invalid selection '{item}'. Allowed options: {sorted(option_ids)}"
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


class QuestionManagers:
    """One ``QuestionManager`` per event loop, plus one for callers that resolve it outside any loop.

    A manager's waiters are asyncio futures, so each loop needs its own. Managers for a loop are dropped with the
    loop. Creation holds a thread lock, so concurrent first calls share one manager.
    """

    __slots__ = ("_by_loop", "_lock", "_outside_loop", "multi_worker_warning_emitted")

    def __init__(self) -> None:
        self._by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, QuestionManager] = WeakKeyDictionary()
        self._lock = Lock()
        self._outside_loop: QuestionManager | None = None
        self.multi_worker_warning_emitted = False

    def get(self) -> QuestionManager:
        loop: asyncio.AbstractEventLoop | None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        with self._lock:
            if loop is None:
                if self._outside_loop is None:
                    self._outside_loop = self._create()
                return self._outside_loop
            manager = self._by_loop.get(loop)
            if manager is None:
                manager = self._create()
                self._by_loop[loop] = manager
            return manager

    def _create(self) -> QuestionManager:
        """A new manager; warns once per process when several HTTP workers would each hold their own waiters."""
        manager = QuestionManager()
        worker_count = settings.http_worker_count
        if worker_count > 1 and not self.multi_worker_warning_emitted:
            logger.warning(
                f"QuestionManager waiters are process-local; Redis mirroring is used when configured "
                f"for cross-worker responses (configured_workers={worker_count}).",
                event="question.manager.process_local_waiters",
            )
            self.multi_worker_warning_emitted = True
        return manager


question_managers = QuestionManagers()


def get_question_manager() -> QuestionManager:
    return question_managers.get()
