"""Failures of MCP server calls, importable without the MCP SDK client stack."""

from __future__ import annotations


class McpClientError(RuntimeError):
    """Raised when an MCP server call fails.

    ``status_code`` carries the underlying HTTP status when the failure was an
    HTTP error response (extracted from the SDK ExceptionGroup), so callers can
    distinguish 401 (dead credential) from 403 (permission) without string
    matching. It is ``None`` for non-HTTP failures (transport, protocol, etc.).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        required_scopes: str | None = None,
        resource_metadata_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.required_scopes = required_scopes
        self.resource_metadata_url = resource_metadata_url


class McpToolResultError(McpClientError):
    """The server completed tools/call and declared an application-level failure."""


class McpRequestTimeoutError(McpClientError):
    """A request timed out; diagnostics deliberately contain no request content."""

    def __init__(self) -> None:
        super().__init__("MCP server request timed out")


class McpReauthRequiredError(RuntimeError):
    """Raised when an MCP OAuth credential is dead and a human must re-authorize.

    Carries the scope so the caller can tell the user who must act. The message
    is redaction-safe and scope-aware.
    """

    def __init__(self, *, server_id: str, server_name: str, credential_scope: str) -> None:
        self.server_id = server_id
        self.server_name = server_name
        self.credential_scope = credential_scope
        action = "re-authorize" if credential_scope == "user" else "a tenant admin must re-authorize"
        super().__init__(
            f"MCP server '{server_name}' requires OAuth re-authorization; {action} the connection to continue"
        )


class McpTokenRefreshError(RuntimeError):
    """Raised on a transient (retryable-by-human-retry, non-definitive) refresh failure.

    Network errors and token-endpoint 5xx responses raise this WITHOUT changing
    the credential status. Messages are redaction-safe.
    """
