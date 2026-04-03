"""
Question manager for structured ask_question workflows.
"""

from __future__ import annotations

import asyncio
import os
from threading import Lock
from weakref import WeakKeyDictionary

from framework.logging.enhanced_logger import get_logger
from framework.models.question_models import QuestionPermissionError, QuestionRequest, QuestionResponse

logger = get_logger()

DEFAULT_QUESTION_TIMEOUT_SECONDS = int(os.getenv("QUESTION_TIMEOUT_SECONDS", "300"))


class QuestionManager:
    """In-memory manager that coordinates pending question requests."""

    def __init__(self):
        self.pending_requests: dict[str, QuestionRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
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
        return future

    async def respond_to_question(
        self,
        *,
        request_id: str,
        responder: str,
        answers: dict[str, str | list[str]],
    ) -> bool:
        """Resolve a pending question request with user-provided answers."""
        request = self.pending_requests.get(request_id)
        future = self.response_futures.get(request_id)
        if request is None or future is None:
            return False
        if request.user_id and responder != request.user_id:
            raise QuestionPermissionError(responder, request_id)

        normalized_answers = self._validate_answers(request, answers)

        if future.done():
            logger.info(
                "Ignoring late answer for resolved question %s from %s",
                request_id,
                responder,
            )
            await self._cleanup_request(request_id)
            return False

        try:
            future.set_result(
                QuestionResponse(
                    request_id=request_id,
                    responder=responder,
                    answers=normalized_answers,
                )
            )
        except asyncio.InvalidStateError:
            logger.info(
                "Question %s future already resolved (concurrent response race) from %s",
                request_id,
                responder,
            )
            await self._cleanup_request(request_id)
            return False
        logger.info("Question %s answered by %s", request_id, responder)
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
                try:
                    future.set_result(
                        QuestionResponse(
                            request_id=request_id,
                            responder="system",
                            answers={},
                            timed_out=True,
                        )
                    )
                    logger.warning("Question %s timed out after %ds", request_id, timeout_seconds)
                except asyncio.InvalidStateError:
                    logger.info("Question %s future already resolved (concurrent response race)", request_id)
            await self._cleanup_request(request_id)
        except asyncio.CancelledError:
            pass

    async def _cleanup_request(self, request_id: str) -> None:
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()

    @staticmethod
    def _validate_answers(
        request: QuestionRequest,
        answers: dict[str, str | list[str]],
    ) -> dict[str, str | list[str]]:
        if not isinstance(answers, dict):
            raise ValueError("answers must be an object")

        if not answers:
            return {}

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
                    if not isinstance(raw_item, str) or not raw_item.strip():
                        raise ValueError(f"Question '{question_id}' contains an invalid selection value")
                    item = raw_item.strip()
                    if item in option_ids or question.allow_freeform:
                        selected.append(item)
                        continue
                    raise ValueError(
                        f"Question '{question_id}' has invalid selection '{item}'. "
                        f"Allowed options: {sorted(option_ids)}"
                    )
                normalized[question_id] = selected
                continue

            if not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError(f"Question '{question_id}' requires a non-empty string answer")
            value = raw_value.strip()
            if value in option_ids or question.allow_freeform:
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
                        "QuestionManager is process-local and not shared across worker processes "
                        "(configured_workers=%s). Use a single worker or a shared backend for "
                        "cross-worker question response handling.",
                        worker_count,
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
                    "QuestionManager is process-local and not shared across worker processes "
                    "(configured_workers=%s). Use a single worker or a shared backend for "
                    "cross-worker question response handling.",
                    worker_count,
                )
                _question_manager_multi_worker_warning_emitted = True
        return manager
