"""Run options + hooks for client-side instrumentation of agent streams.

Hooks fire in-process as the SDK drains the SSE stream from the server. They
let callers observe, tag, redact, or auto-respond to agent events without
modifying server-side tool definitions.

Hook contract:
    async def my_hook(ctx: HookContext) -> Decision | None: ...

Returning `Block(reason=...)` cancels the in-flight tool/approval (best-effort)
and skips the event downstream. Returning `Allow()` or `None` lets the event
through unchanged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import inspect
import logging
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from pydantic import BaseModel

from agentflow.events import ApprovalRequired, Event, ToolCallStarted

if TYPE_CHECKING:  # pragma: no cover
    from agentflow._client import AsyncAgentFlow


logger = logging.getLogger("agentflow.runs")


HookName = Literal["PreToolUse", "PostToolUse", "OnEvent", "OnApproval"]


@dataclass(frozen=True)
class Allow:
    """Hook return value indicating the event should pass through."""


@dataclass(frozen=True)
class Block:
    """Hook return value indicating the event should be blocked.

    For `PreToolUse`, the SDK issues `client.cancellations.cancel(call_id)`
    against the in-flight tool call. For `OnApproval`, the SDK auto-denies the
    pending approval. For `OnEvent` / `PostToolUse`, the event is dropped from
    the downstream stream.
    """

    reason: str | None = None


Decision: TypeAlias = Allow | Block | None


@dataclass(frozen=True)
class HookContext:
    """Argument passed to every hook invocation."""

    event: Event
    client: AsyncAgentFlow
    options: RunOptions


Hook: TypeAlias = Callable[[HookContext], Awaitable[Decision] | Decision]


@dataclass
class RunOptions:
    """Per-run options for `Conversation.send` / `Conversation.stream` / `agents.run`.

    Attributes:
        timeout: Per-call HTTP timeout in seconds. Falls back to client default.
        knowledge_base_ids: KB IDs to retrieve from before the agent runs.
        attachment_ids: Pre-uploaded attachment IDs to attach to this turn.
        sfdc_context_ids: Salesforce records to attach as structured context.
        model_override: LLM model id to use for this run (e.g. "gpt-4o").
        verbose: Emit nested execution events (tool/sub-agent start/end) too.
        response_model: Pydantic model the SDK will parse the final text into.
        hooks: Mapping from hook name to a list of callbacks.
        extra: Extra keys forwarded verbatim into the chat request body.
    """

    timeout: float | None = None
    knowledge_base_ids: list[str] | None = None
    attachment_ids: list[str] | None = None
    sfdc_context_ids: list[dict[str, str]] | None = None
    model_override: str | None = None
    verbose: bool | None = None
    response_model: type[BaseModel] | None = None
    hooks: dict[HookName, list[Hook]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def merge(self, other: RunOptions | None) -> RunOptions:
        """Return a copy with `other`'s explicit fields layered on top.

        A field counts as "explicit" when its value is not `None`. Hooks and
        `extra` are concatenated/merged so callers can layer per-call instrumentation
        on top of client-wide defaults.
        """
        if other is None:
            return self
        merged_hooks: dict[HookName, list[Hook]] = {name: list(callbacks) for name, callbacks in self.hooks.items()}
        for name, callbacks in other.hooks.items():
            merged_hooks.setdefault(name, []).extend(callbacks)
        return RunOptions(
            timeout=other.timeout if other.timeout is not None else self.timeout,
            knowledge_base_ids=other.knowledge_base_ids
            if other.knowledge_base_ids is not None
            else self.knowledge_base_ids,
            attachment_ids=other.attachment_ids if other.attachment_ids is not None else self.attachment_ids,
            sfdc_context_ids=other.sfdc_context_ids if other.sfdc_context_ids is not None else self.sfdc_context_ids,
            model_override=other.model_override if other.model_override is not None else self.model_override,
            verbose=other.verbose if other.verbose is not None else self.verbose,
            response_model=other.response_model if other.response_model is not None else self.response_model,
            hooks=merged_hooks,
            extra={**self.extra, **other.extra},
        )

    def to_chat_payload(self, message: str) -> dict[str, Any]:
        """Build the JSON body for `POST /agent/{agent_id}/chat`."""
        payload: dict[str, Any] = {
            "message": message,
            "stream": True,
            "verbose": bool(self.verbose),
        }
        if self.knowledge_base_ids is not None:
            payload["knowledge_base_ids"] = self.knowledge_base_ids
        if self.attachment_ids is not None:
            payload["attachment_ids"] = self.attachment_ids
        if self.sfdc_context_ids is not None:
            payload["sfdc_context_ids"] = self.sfdc_context_ids
        if self.model_override is not None:
            payload["model_override"] = self.model_override
        payload.update(self.extra)
        return payload


async def invoke_hooks(
    name: HookName,
    *,
    options: RunOptions,
    event: Event,
    client: AsyncAgentFlow,
) -> Decision:
    """Run every hook registered under `name`. First non-None decision wins.

    Hook exceptions are logged and treated as `Allow` so a buggy hook never
    deadlocks an agent stream.
    """
    callbacks = options.hooks.get(name)
    if not callbacks:
        return Allow()
    ctx = HookContext(event=event, client=client, options=options)
    for callback in callbacks:
        try:
            result = callback(ctx)
            if inspect.isawaitable(result):
                result = await result
        except Exception:
            logger.exception("Hook %s raised; treating as Allow", _callback_name(callback))
            continue
        if result is None or isinstance(result, Allow):
            continue
        if isinstance(result, Block):
            return result
        logger.warning(
            "Hook %s returned unexpected value %r; treating as Allow",
            _callback_name(callback),
            result,
        )
    return Allow()


async def apply_block(
    block: Block,
    *,
    name: HookName,
    event: Event,
    client: AsyncAgentFlow,
) -> None:
    """Run side-effects for a `Block` decision.

    `PreToolUse` cancels the in-flight tool call; `OnApproval` auto-denies the
    pending approval. Other hooks have no side-effect — the event is just
    dropped from the downstream stream.
    """
    if name == "PreToolUse" and isinstance(event, ToolCallStarted):
        try:
            await client.cancellations.cancel(event.call_id)
        except Exception:
            logger.exception("PreToolUse Block: cancel(%s) failed", event.call_id)
        return
    if name == "OnApproval" and isinstance(event, ApprovalRequired):
        try:
            await client.approvals.respond(
                event.approval_id,
                decision="denied",
                reason=block.reason,
            )
        except Exception:
            logger.exception("OnApproval Block: respond(%s) failed", event.approval_id)


def _callback_name(callback: Hook) -> str:
    return getattr(callback, "__qualname__", getattr(callback, "__name__", repr(callback)))


__all__ = [
    "Allow",
    "Block",
    "Decision",
    "Hook",
    "HookContext",
    "HookName",
    "RunOptions",
    "apply_block",
    "invoke_hooks",
]
