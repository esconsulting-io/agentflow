"""Offer integration access through durable cards without widening tool authority."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Any, Literal

from pydantic import Field

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.exceptions import ToolError
from agentflow_core.integrations.action_requests import offer_integrations
from agentflow_core.models.executable import Event, EventMetadata, EventType

SUGGEST_INTEGRATIONS_DESCRIPTION = """Show a card to connect or enable integrations from
<integration_directory> that you lack.
The app renders the card; do not describe it. Say one sentence that you cannot do it yet and they can connect
below.
Use it for indirect needs too: documents or files need a documents entry; bugs, tickets or what shipped need
an issues entry; designs need a design entry.
Use a failing integration's id when the user must reconnect. Proactive suggestions are allowed once per
conversation only when clearly useful.
Do not call when a working tool already exists, when relevance is uncertain, for unknown ids, or repeatedly
after an offer or dismissal.
topic is a generic lowercase noun with no brand name, such as documents. Never ask for passwords, API keys,
tokens or codes in chat."""


@tool(
    auth="internal",
    supports_async=False,
    cache="never",
    concurrency="coordination",
    label="Suggest Integrations",
    tags=["integrations", "connections"],
    group="Agent Capabilities",
    icon="plug-2",
    description=SUGGEST_INTEGRATIONS_DESCRIPTION,
)
async def suggest_integrations(
    entry_ids: Annotated[list[str], Field(min_length=1, max_length=3)],
    topic: Annotated[str, Field(pattern=r"^[a-z]+( [a-z]+)?$", max_length=24)],
    trigger: Literal["user_asked", "proactive"],
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    principal = get_auth_principal()
    if principal is None:
        raise ToolError(
            tool_name="suggest_integrations",
            error_type="INTEGRATION_SUGGESTION_UNAVAILABLE",
            message="Connect integrations in Settings → Connections, then rerun this request.",
            is_retryable=False,
        )
    try:
        offer = await offer_integrations(
            principal=principal, runtime=runtime, entry_ids=entry_ids, topic=topic, trigger=trigger, origin="suggestion"
        )
    except (ValueError, LookupError, PermissionError) as exc:
        raise ToolError(
            tool_name="suggest_integrations", error_type="VALIDATION_ERROR", message=str(exc), is_retryable=False
        ) from exc
    if offer.payload is not None:
        yield Event(
            type=EventType.INTEGRATION_ACTION,
            call_id=runtime.execution.call_id,
            parent_call_id=runtime.execution.parent_call_id,
            root_call_id=runtime.execution.root_call_id,
            content=offer.payload,
            metadata=EventMetadata(
                icon="plug-2",
                display_name="Connect integration",
                content_type="integration_action",
                show_prompt_to_user=True,
            ),
        )
    yield offer.result
