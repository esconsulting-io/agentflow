"""
Question manager for structured ask_question workflows.
"""

from __future__ import annotations

import asyncio

from framework.logging.enhanced_logger import get_logger
from framework.models.question_models import QuestionPermissionError, QuestionRequest, QuestionResponse

logger = get_logger()


class QuestionManager:
    """In-memory manager that coordinates pending question requests."""

    def __init__(self):
        self.pending_requests: dict[str, QuestionRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        logger.info("QuestionManager initialized")

    def register_request(self, request: QuestionRequest) -> asyncio.Future:
        """Register a pending request and return the response future."""
        self.pending_requests[request.id] = request
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.response_futures[request.id] = future
        self.timeout_tasks[request.id] = asyncio.create_task(
            self._handle_request_timeout(request.id, request.timeout_seconds)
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

        future.set_result(
            QuestionResponse(
                request_id=request_id,
                responder=responder,
                answers=normalized_answers,
            )
        )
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
        try:
            await asyncio.sleep(timeout_seconds)
            future = self.response_futures.get(request_id)
            request = self.pending_requests.get(request_id)
            if future is None or request is None:
                return
            if not future.done():
                future.set_exception(
                    TimeoutError(f"Question request {request_id} timed out after {timeout_seconds} seconds")
                )
                logger.warning("Question request %s timed out", request_id)
            await self._cleanup_request(request_id)
        except asyncio.CancelledError:
            return

    async def _cleanup_request(self, request_id: str) -> None:
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done() and timeout_task is not asyncio.current_task():
            timeout_task.cancel()

    @staticmethod
    def _validate_answers(
        request: QuestionRequest,
        answers: dict[str, str | list[str]],
    ) -> dict[str, str | list[str]]:
        if not isinstance(answers, dict) or not answers:
            raise ValueError("answers must be a non-empty object")

        by_question_id = {question.id: question for question in request.questions}
        normalized: dict[str, str | list[str]] = {}

        # Reject unknown question IDs early.
        unknown_ids = [qid for qid in answers if qid not in by_question_id]
        if unknown_ids:
            raise ValueError(f"Unknown question ids in response: {unknown_ids}")

        for question_id, question in by_question_id.items():
            if question_id not in answers:
                raise ValueError(f"Missing answer for question '{question_id}'")

            raw_value = answers[question_id]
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
                f"Question '{question_id}' has invalid selection '{value}'. "
                f"Allowed options: {sorted(option_ids)}"
            )

        return normalized


_question_manager: QuestionManager | None = None


def get_question_manager() -> QuestionManager:
    global _question_manager
    if _question_manager is None:
        _question_manager = QuestionManager()
    return _question_manager
