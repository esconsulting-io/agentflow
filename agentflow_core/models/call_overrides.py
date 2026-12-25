"""Per-run LLM and sub-agent options shared by dispatch and continuation."""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic import TypeAdapter

from agentflow_core.llm.reasoning import ReasoningConfig


@dataclasses.dataclass(frozen=True)
class LLMCallOverrides:
    """The LLM tuning knobs for one agent run, resolved once in
    ``Agent._prepare_run`` and threaded as a single value through the chat
    turn loop, tool dispatch, and the executor's per-turn snapshot.

    Frozen so a per-turn variant (the post-first-turn ``tool_choice`` reset and
    the forced-final ``tool_choice="none"`` override) is produced with
    ``dataclasses.replace`` rather than mutating the shared run-wide value.
    """

    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    verbosity: str | None = None
    reasoning: ReasoningConfig | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: bool | None = None
    reasoning_summary: str | None = None
    show_reasoning: bool | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None


# Built once: approval and continuation cursors persist LLMCallOverrides as JSON.
LLM_CALL_OVERRIDES_ADAPTER = TypeAdapter(LLMCallOverrides)


@dataclasses.dataclass(frozen=True)
class SubAgentToolOverrides:
    """Validated tool-call controls explicitly supplied in one sub-agent tool payload.

    ``supplied_fields`` preserves the distinction between an omitted control
    and an explicit null. Approval may change a control to null and must be
    able to clear the value resolved before approval; omitted fields retain
    the original dispatch fallback.
    """

    supplied_fields: frozenset[str]
    blocking: bool | None = None
    voice: str | None = None
    style: str | None = None
    verbosity: str | None = None


def resolve_sub_agent_tool_overrides(
    tool_args: dict[str, Any],
    active_control_fields: frozenset[str] | set[str],
) -> SubAgentToolOverrides:
    """Resolve one sub-agent payload's active controls exactly once."""

    supplied_fields = frozenset(tool_args).intersection(active_control_fields)
    return SubAgentToolOverrides(
        supplied_fields=supplied_fields,
        blocking=tool_args.get("blocking") if "blocking" in supplied_fields else None,
        voice=tool_args.get("voice") if "voice" in supplied_fields else None,
        style=tool_args.get("style") if "style" in supplied_fields else None,
        verbosity=tool_args.get("verbosity") if "verbosity" in supplied_fields else None,
    )
