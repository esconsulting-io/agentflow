"""Helpers for tool-owned streamed artifact generation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
import contextlib
from dataclasses import dataclass
from typing import Any, cast

from framework.artifacts.progress import artifact_result_delta_payload
from framework.cancellation import OperationCancelled
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.streaming.artifact_middleware import ArtifactMiddleware


@contextlib.asynccontextmanager
async def _closing_async_iterator(stream: AsyncIterator[Any]) -> AsyncIterator[AsyncIterator[Any]]:
    try:
        yield stream
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            await cast(Callable[[], Awaitable[None]], aclose)()


@dataclass(frozen=True)
class StreamedJsonArtifactResult:
    artifact_id: str
    content: dict[str, Any]


def _artifact_content(artifact: Any) -> dict[str, Any]:
    content = getattr(artifact, "content", None)
    return content if isinstance(content, dict) else {}


def _artifact_state(artifact: Any) -> dict[str, Any]:
    state = getattr(artifact, "state", None)
    return state if isinstance(state, dict) else {}


def _artifact_stream_state(stream_status: str, phase: str, status_label: str) -> dict[str, str]:
    return {
        "stream_status": stream_status,
        "progress_phase": phase,
        "status_label": status_label,
    }


async def _persist_canonical_artifact_content(
    *,
    artifact_id: str,
    artifact_type: str,
    conversation_id: str,
    message_id: str,
    content: dict[str, Any],
) -> dict[str, Any] | None:
    artifact = await ArtifactService.update_artifact_content(
        artifact_id=artifact_id,
        content=content,
        updated_by_part_id=message_id,
        validate_content=False,
        bump_conversation_activity=False,
    )
    if artifact is None:
        return None
    return artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        state=_artifact_state(artifact),
    )


def _extract_chat_completion_piece(chunk: Any) -> str | None:
    try:
        delta = chunk.choices[0].delta
        piece = getattr(delta, "content", None)
    except (AttributeError, IndexError, KeyError):
        return None
    return piece if isinstance(piece, str) and piece else None


def _latest_streamed_artifact_id(
    middleware: ArtifactMiddleware,
    latest_artifact_id: str | None,
) -> str | None:
    if latest_artifact_id:
        return latest_artifact_id
    streamed_artifact_ids = middleware.streamed_artifact_ids
    return streamed_artifact_ids[-1] if streamed_artifact_ids else None


async def _mark_streamed_artifact_state(
    artifact_id: str,
    stream_status: str,
    phase: str,
    status_label: str,
) -> Any | None:
    return await ArtifactService.update_artifact_state(
        artifact_id=artifact_id,
        state=_artifact_stream_state(stream_status, phase, status_label),
    )


async def _rescue_streamed_artifact(
    middleware: ArtifactMiddleware,
    exc: BaseException,
    latest_artifact_id: str | None,
    *,
    artifact_type: str,
    stream_status: str,
    phase: str,
    status_label: str,
) -> list[dict[str, Any]]:
    with contextlib.suppress(Exception):
        await middleware.rescue_on_exception(exc)
    artifact_id = _latest_streamed_artifact_id(middleware, latest_artifact_id)
    if not artifact_id:
        return []

    artifact = None
    with contextlib.suppress(Exception):
        artifact = await _mark_streamed_artifact_state(artifact_id, stream_status, phase, status_label)
    content = _artifact_content(artifact) if artifact is not None else {}
    state = (
        _artifact_state(artifact)
        if artifact is not None
        else _artifact_stream_state(
            stream_status,
            phase,
            status_label,
        )
    )
    payload = artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=middleware.conversation_id,
        content=content,
        state=state,
    )
    return [payload] if payload else []


async def stream_json_artifact_from_chat_completion(
    stream: AsyncIterator[Any],
    *,
    artifact_type: str,
    conversation_id: str,
    message_id: str,
    tool_name: str,
    validate_response_content: Callable[[str], dict[str, Any]],
    cancelled_status_label: str,
    error_status_label: str,
) -> AsyncGenerator[dict[str, Any] | StreamedJsonArtifactResult, None]:
    """Stream a structured chat-completion response through artifact middleware."""
    middleware = ArtifactMiddleware(
        conversation_id,
        message_id,
        expand_cache_refs=False,
        force_streaming_artifact_types={artifact_type},
    )
    latest_artifact_id: str | None = None

    try:
        response_content = ""
        async with _closing_async_iterator(stream) as open_stream:
            await middleware.process_chunk(f"<{artifact_type}>")
            for payload in middleware.drain_live_stream_payloads():
                if payload.get("type") == "artifact_result_delta":
                    latest_artifact_id = payload.get("artifact_id")
                yield payload

            async for chunk in open_stream:
                piece = _extract_chat_completion_piece(chunk)
                if not piece:
                    continue
                response_content += piece
                await middleware.process_chunk(piece)
                for payload in middleware.drain_live_stream_payloads():
                    if payload.get("type") == "artifact_result_delta":
                        latest_artifact_id = payload.get("artifact_id")
                    yield payload

        if not response_content:
            raise ToolError(f"{tool_name} produced empty response content", tool_name=tool_name)

        artifact_content = validate_response_content(response_content)
        artifact_id = _latest_streamed_artifact_id(middleware, latest_artifact_id)
        if not artifact_id:
            raise ToolError(f"{tool_name} did not produce a {artifact_type} artifact", tool_name=tool_name)

        await middleware.process_chunk(f"</{artifact_type}>")
        for payload in middleware.drain_live_stream_payloads():
            if payload.get("type") == "artifact_result_delta":
                latest_artifact_id = payload.get("artifact_id")
                continue
            yield payload

        canonical_payload = await _persist_canonical_artifact_content(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            conversation_id=conversation_id,
            message_id=message_id,
            content=artifact_content,
        )
        if canonical_payload:
            yield canonical_payload
        else:
            raise ToolError(f"{tool_name} could not persist final {artifact_type} artifact", tool_name=tool_name)

        yield StreamedJsonArtifactResult(artifact_id=artifact_id, content=artifact_content)
    except OperationCancelled as exc:
        rescue_payloads = await _rescue_streamed_artifact(
            middleware,
            exc,
            latest_artifact_id,
            artifact_type=artifact_type,
            stream_status="cancelled",
            phase="cancelled",
            status_label=cancelled_status_label,
        )
        for payload in rescue_payloads:
            yield payload
        for payload in middleware.drain_live_stream_payloads():
            yield payload
        raise
    except asyncio.CancelledError as exc:
        await _rescue_streamed_artifact(
            middleware,
            exc,
            latest_artifact_id,
            artifact_type=artifact_type,
            stream_status="cancelled",
            phase="cancelled",
            status_label=cancelled_status_label,
        )
        raise
    except GeneratorExit as exc:
        await _rescue_streamed_artifact(
            middleware,
            exc,
            latest_artifact_id,
            artifact_type=artifact_type,
            stream_status="cancelled",
            phase="cancelled",
            status_label=cancelled_status_label,
        )
        raise
    except Exception as exc:
        rescue_payloads = await _rescue_streamed_artifact(
            middleware,
            exc,
            latest_artifact_id,
            artifact_type=artifact_type,
            stream_status="error",
            phase="error",
            status_label=error_status_label,
        )
        for payload in rescue_payloads:
            yield payload
        for payload in middleware.drain_live_stream_payloads():
            yield payload
        raise
