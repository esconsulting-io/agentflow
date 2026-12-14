"""Copy-on-write attachment fitting shared by history and assembled request budgets."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from framework.context.message_roles import MessageRole
from framework.context.turn_input import defer_next_attached_document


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
    """Defer latest user attachment bodies until the measured window fits.

    History fitting measures one recent message at a time; outbound fitting
    measures the complete request, including its system prefix and tools. Both
    retain attachment manifests and never mutate cached transcript messages.
    Non-attachment overflow remains the caller's compaction/error decision.
    """
    fitted = list(messages)
    tokens = await count_tokens(fitted)
    deferred_count = 0
    while tokens > token_limit:
        for index in range(len(fitted) - 1, -1, -1):
            message = fitted[index]
            if message.get("role") != MessageRole.USER:
                continue
            content, changed = defer_next_attached_document(message.get("content"))
            if changed:
                fitted[index] = {**message, "content": content}
                deferred_count += 1
                tokens = await count_tokens(fitted)
                break
        else:
            break
    return AttachmentBudgetFit(fitted, tokens, deferred_count)
