"""What a chat-only member may call (``AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS``, docs/chat-only-members.md).

The shared authentication dependencies call ``require_chat_only_route`` for every request, so a route that is not
listed here is refused: a new Core route, a read and an extension route alike. List a route only when chatting needs
it and it neither changes anything outside the caller's conversations nor calls an address the caller supplies.
"""

from fastapi import Request, status

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.authorization import principal_is_chat_only
from agentflow_core.identity.principal import AuthenticatedPrincipal

CHAT_ONLY_DENIED_MESSAGE = "This account can only chat in this workspace."
CHAT_ONLY_CALLBACK_DENIED_MESSAGE = "This account cannot send chat results to a callback address."

CHAT_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    (method, f"/api/v1{path}")
    for method, path in (
        # What the chat screen shows before the first message.
        ("GET", "/features"),
        ("GET", "/models"),
        ("GET", "/agents"),
        ("GET", "/agents/{agent_id}"),
        ("GET", "/agents/{agent_id}/manifest"),
        ("GET", "/settings"),
        ("GET", "/icons"),
        ("GET", "/icons/{asset_id}/image"),
        ("GET", "/artifact-types"),
        ("GET", "/artifact-types/{artifact_type_id}"),
        # Admin-only: its own ``tenant_admin_required`` refusal tells the web app to offer a member only chat.
        ("GET", "/admin/scopes/providers"),
        # Turns.
        ("POST", "/agents/{agent_id}/chat"),
        ("POST", "/agents/{agent_id}/prewarm"),
        ("POST", "/conversations/{conversation_id}/turns"),
        ("POST", "/conversations/{conversation_id}/turns/{message_id}/retry"),
        ("POST", "/conversations/{conversation_id}/turns/{message_id}/regenerate"),
        ("POST", "/runs/client-request/prepare"),
        ("POST", "/runs/client-request/cancel"),
        ("GET", "/runs/{run_id}"),
        ("GET", "/runs/{run_id}/events"),
        ("POST", "/runs/{run_id}/cancel"),
        ("POST", "/cancel/client-request/prepare"),
        ("POST", "/cancel/client-request"),
        ("POST", "/cancel/conversation-message"),
        ("POST", "/cancel/run/{run_id}"),
        ("POST", "/cancel/background-task/{task_id}"),
        ("POST", "/cancel/{call_id}"),
        ("GET", "/cancel/active-calls"),
        # Conversations.
        ("GET", "/conversations"),
        ("POST", "/conversations"),
        ("GET", "/conversations/counts"),
        ("GET", "/conversations/search"),
        ("GET", "/conversations/titles"),
        ("GET", "/conversations/{conversation_id}"),
        ("PATCH", "/conversations/{conversation_id}"),
        ("DELETE", "/conversations/{conversation_id}"),
        ("GET", "/conversations/{conversation_id}/messages"),
        ("GET", "/conversations/{conversation_id}/timeline"),
        ("GET", "/conversations/{conversation_id}/stream"),
        ("GET", "/conversations/{conversation_id}/changes/stream"),
        ("GET", "/conversations/{conversation_id}/runs"),
        ("GET", "/conversations/{conversation_id}/runs/{run_id}"),
        ("GET", "/conversations/{conversation_id}/runs/{run_id}/events"),
        ("GET", "/conversations/{conversation_id}/goal"),
        ("GET", "/conversations/{conversation_id}/grants"),
        ("GET", "/conversations/{conversation_id}/markers"),
        ("GET", "/conversations/{conversation_id}/context-usage/{call_id}"),
        ("GET", "/conversations/{conversation_id}/cached-results/{cache_id}"),
        ("GET", "/conversations/{conversation_id}/cached-results/{cache_id}/items"),
        ("GET", "/conversations/{conversation_id}/datasets/{cache_id}"),
        ("POST", "/conversations/{conversation_id}/mark-read"),
        ("POST", "/conversations/{conversation_id}/attention/dismiss"),
        ("PATCH", "/conversations/{conversation_id}/parts/{part_id}/feedback"),
        ("DELETE", "/conversations/{conversation_id}/parts/{part_id}"),
        # Questions and approvals a turn is waiting on.
        ("POST", "/questions/{question_id}/respond"),
        ("GET", "/approvals/pending"),
        ("GET", "/approvals/{approval_id}"),
        ("POST", "/approvals/{approval_id}/respond"),
        ("DELETE", "/approvals/{approval_id}"),
        # Artifacts and citations in an answer.
        ("GET", "/conversations/{conversation_id}/artifacts"),
        ("GET", "/artifacts/{artifact_id}"),
        ("PATCH", "/artifacts/{artifact_id}/state"),
        ("POST", "/artifacts/{artifact_id}/action"),
        ("POST", "/artifact-views"),
        ("PATCH", "/artifact-views"),
        ("POST", "/artifact-views/{command_id}/respond"),
        ("GET", "/documents/citation-text"),
        ("GET", "/documents/attachment-citation-text"),
        ("GET", "/documents/slide-preview"),
        ("GET", "/documents/download"),
        ("GET", "/documents/viewer"),
        # Attachments and mentions in a message.
        ("GET", "/attachments/policy"),
        ("GET", "/attachments"),
        ("POST", "/attachments"),
        ("GET", "/attachments/{file_id}"),
        ("GET", "/attachments/{file_id}/metadata"),
        ("GET", "/attachments/{file_id}/content"),
        ("GET", "/attachments/{file_id}/excerpt"),
        ("GET", "/attachments/{file_id}/download"),
        ("DELETE", "/attachments/{file_id}"),
        ("GET", "/agents/{agent_id}/attachments"),
        ("POST", "/agents/{agent_id}/attachments"),
        ("GET", "/agents/{agent_id}/attachments/{file_id}"),
        ("GET", "/agents/{agent_id}/attachments/{file_id}/content"),
        ("GET", "/agents/{agent_id}/attachments/{file_id}/download"),
        ("DELETE", "/agents/{agent_id}/attachments/{file_id}"),
        ("GET", "/agents/{agent_id}/mention-types"),
        ("GET", "/agents/{agent_id}/mention-types/{mention_type_id}/search"),
        ("POST", "/mentions/hover"),
        ("POST", "/mentions/resolve"),
        # Renews the caller's own runtime session.
        ("POST", "/auth/runtime/refresh"),
    )
)


def _denied(message: str) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.CHAT_ONLY_MEMBER, message)


def require_chat_only_route(principal: AuthenticatedPrincipal, request: Request) -> None:
    """Refuse a chat-only member on every route outside ``CHAT_ONLY_ROUTES``."""
    if not principal_is_chat_only(principal):
        return
    path = getattr(request.scope.get("route"), "path", None)
    if (request.method, path) not in CHAT_ONLY_ROUTES:
        raise _denied(CHAT_ONLY_DENIED_MESSAGE)


def require_full_member(principal: AuthenticatedPrincipal) -> None:
    """Refuse a chat-only member at an entry point that has no route authentication dependency."""
    if principal_is_chat_only(principal):
        raise _denied(CHAT_ONLY_DENIED_MESSAGE)


def require_callback_allowed(principal: AuthenticatedPrincipal, callback_url: str | None) -> None:
    """Refuse a chat-only member who asks the server to call an address when the turn ends."""
    if callback_url is not None and principal_is_chat_only(principal):
        raise _denied(CHAT_ONLY_CALLBACK_DENIED_MESSAGE)
