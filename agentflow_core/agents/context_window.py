"""Copy-on-write attachment fitting shared by history and assembled request budgets."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.turn_input import defer_next_attached_document


@dataclass(frozen=True, slots=True)
class AttachmentBudgetFit:
    messages: list[dict[str, Any]]
    tokens: int
    deferred_count: int


async def fit_attachment_context(
    messages: list[dict[str, Any]],
    *,
    token_limit: int,
    count_tokens: Callable[[list[dict[str, Any]]], Awaitable[int]],
) -> AttachmentBudgetFit:
    """Defer older user attachment bodies until the measured window fits.

    History fitting measures one recent message at a time; outbound fitting
    measures the complete request, including its system prefix and tools. Both
    retain attachment manifests and never mutate cached transcript messages.
    Non-attachment overflow remains the caller's compaction/error decision.
    """
    fitted = list(messages)
    tokens = await count_tokens(fitted)
    deferred_count = 0
    for index, message in enumerate(fitted):
        if tokens <= token_limit:
            break
        if message.get("role") != MessageRole.USER:
            continue
        content = message.get("content")
        while tokens > token_limit:
            content, changed = defer_next_attached_document(content, shrinking_only=True)
            if not changed:
                break
            previous = fitted[index]
            fitted[index] = {**message, "content": content}
            measured = await count_tokens(fitted)
            if measured >= tokens:
                fitted[index] = previous
                break
            deferred_count += 1
            tokens = measured
    return AttachmentBudgetFit(fitted, tokens, deferred_count)
