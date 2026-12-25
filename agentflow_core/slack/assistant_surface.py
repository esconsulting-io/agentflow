from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.slack.events import SlackTurn
from agentflow_core.slack.stream_sink import SlackStreamError, _call_slack_api, _ensure_ok

logger = get_logger()

_ASSISTANT_THREAD_METADATA_ROUTES = frozenset(
    {
        "message.im",
        "app_mention",
        "assistant_thread_started",
        "assistant_thread_context_changed",
    }
)
SLACK_ASSISTANT_PROMPT_ROUTES = frozenset(
    {
        "message.im",
        "app_mention",
        "assistant_thread_started",
        "assistant_thread_context_changed",
    }
)
SLACK_ASSISTANT_WORKING_STATUS = "is working on your request..."
SLACK_ASSISTANT_LOADING_MESSAGES: tuple[str, ...] = (
    "Reading the Slack thread...",
    "Checking AgentFlow context...",
    "Drafting a response...",
)
_SUGGESTED_PROMPTS: list[dict[str, str]] = [
    {
        "title": "Find next steps",
        "message": "What are the next steps from this Slack conversation?",
    },
    {
        "title": "Draft a response",
        "message": "Draft a concise response I can send back to this Slack conversation.",
    },
    {
        "title": "Summarize context",
        "message": "Summarize the current Slack context and highlight anything that needs attention.",
    },
]


async def seed_assistant_thread(slack_client: Any, turn: SlackTurn) -> None:
    """Add native Slack assistant prompts for assistant side-panel threads."""
    await _set_assistant_thread_prompts(
        slack_client,
        turn,
        title="Ask AgentFlow",
        prompts=_SUGGESTED_PROMPTS,
    )


async def set_assistant_follow_up_prompts(
    slack_client: Any,
    turn: SlackTurn,
    *,
    prompts: Sequence[Mapping[str, str]],
) -> None:
    """Add native Slack suggested prompts after a completed AgentFlow response."""
    if not prompts:
        return
    await _set_assistant_thread_prompts(
        slack_client,
        turn,
        title="Recommended next prompts",
        prompts=prompts,
    )


async def _set_assistant_thread_prompts(
    slack_client: Any,
    turn: SlackTurn,
    *,
    title: str,
    prompts: Sequence[Mapping[str, str]],
) -> None:
    if turn.route not in SLACK_ASSISTANT_PROMPT_ROUTES:
        return
    await _best_effort_assistant_call(
        slack_client,
        "assistant.threads.setSuggestedPrompts",
        channel_id=turn.channel_id,
        thread_ts=turn.thread_ts,
        title=title,
        prompts=[dict(prompt) for prompt in prompts],
    )


async def set_assistant_thread_status(
    slack_client: Any,
    turn: SlackTurn,
    status: str,
    *,
    loading_messages: Sequence[str] | None = None,
) -> None:
    """Set or clear Slack's native AI assistant loading state."""
    if turn.route not in _ASSISTANT_THREAD_METADATA_ROUTES:
        return
    kwargs: dict[str, Any] = {
        "channel_id": turn.channel_id,
        "thread_ts": turn.thread_ts,
        "status": status,
    }
    if status and loading_messages:
        kwargs["loading_messages"] = list(loading_messages)
    await _best_effort_assistant_call(
        slack_client,
        "assistant.threads.setStatus",
        **kwargs,
    )


async def set_assistant_thread_title(slack_client: Any, turn: SlackTurn) -> None:
    """Use the first user message as the native Slack assistant thread title."""
    if turn.route not in _ASSISTANT_THREAD_METADATA_ROUTES:
        return
    title = _thread_title(turn.text)
    if title is None:
        return
    await _best_effort_assistant_call(
        slack_client,
        "assistant.threads.setTitle",
        channel_id=turn.channel_id,
        thread_ts=turn.thread_ts,
        title=title,
    )


async def _best_effort_assistant_call(slack_client: Any, method_name: str, **kwargs: Any) -> None:
    try:
        response = await _call_slack_api(slack_client, method_name, **kwargs)
        _ensure_ok(response)
    except SlackStreamError as exc:
        logger.info(
            "Slack assistant surface call skipped",
            event="slack_assistant_surface_skipped",
            data={"method": method_name, "reason": str(exc), **_loggable_thread_args(kwargs)},
        )
    except Exception:
        logger.exception(
            "Slack assistant surface call failed",
            event="slack_assistant_surface_failed",
            data={"method": method_name, **_loggable_thread_args(kwargs)},
        )


def _thread_title(text: str) -> str | None:
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not first_line:
        return None
    if len(first_line) <= 80:
        return first_line
    return first_line[:77].rstrip() + "..."


def _loggable_thread_args(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "channel_id": kwargs.get("channel_id"),
        "thread_ts": kwargs.get("thread_ts"),
    }
