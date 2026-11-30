"""The ``requires=`` contract of code-defined tools and its missing-connection result.

A tool that calls a provider with a member's account declares it::

    @tool(auth="internal", requires=[Connection("google", capabilities=["drive.read"], owner="user")])
    async def find_docs(query: str, *, runtime: ToolRuntimeContext) -> dict: ...

Before the tool body runs, the framework resolves the invoking member's default account for every requirement.
When one is missing, expired, or lacks a capability, the call fails with ``ConnectionRequiredError``, whose
``details["connection_required"]`` lists one ``MissingConnection`` per unmet requirement for the app to render
as a connect or reconnect prompt.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from framework.exceptions import ToolError
from framework.integrations.manifests import get_connection_provider

ConnectionRequirementOwner = Literal["user"]
MissingConnectionReason = Literal[
    "not_connected",
    "needs_reauth",
    "missing_capabilities",
    "disabled",
    "no_personal_account",
    "provider_disabled",
]
CONNECTION_REQUIRED_ERROR_TYPE = "CONNECTION_REQUIRED"


@dataclass(frozen=True, slots=True, init=False)
class Connection:
    """One provider account a tool needs: whose account (``owner``) and which manifest capabilities."""

    provider: str
    capabilities: tuple[str, ...]
    owner: ConnectionRequirementOwner

    def __init__(self, provider: str, *, capabilities: Sequence[str], owner: ConnectionRequirementOwner) -> None:
        if isinstance(capabilities, str) or not isinstance(capabilities, Sequence):
            raise TypeError("Connection capabilities must be a sequence of capability names")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "capabilities", tuple(capabilities))
        object.__setattr__(self, "owner", owner)
        self._validate()

    def _validate(self) -> None:
        manifest = get_connection_provider(self.provider)
        spec = manifest.connection
        if spec is None:
            raise ValueError(f"Provider {self.provider!r} has no connection section")
        if self.owner != "user":
            raise ValueError(
                f"Connection owner {self.owner!r} is not supported; tools act with the invoking member's account"
            )
        if self.owner not in spec.ownership:
            raise ValueError(f"{manifest.display_name} does not support {self.owner!r} connections")
        if not self.capabilities:
            raise ValueError(f"Connection to {self.provider!r} must name at least one capability")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError(f"Connection to {self.provider!r} names a capability twice")
        for name in self.capabilities:
            spec.capability(name)


def normalize_connection_requirements(
    requires: Sequence[Connection] | None, *, owner_label: str
) -> tuple[Connection, ...]:
    """Validate a tool's ``requires=`` list: ``Connection`` values, at most one per provider."""
    if requires is None:
        return ()
    if isinstance(requires, Connection) or not isinstance(requires, Sequence):
        raise TypeError(f"{owner_label} requires must be a list of Connection values")
    requirements = tuple(requires)
    for requirement in requirements:
        if not isinstance(requirement, Connection):
            raise TypeError(f"{owner_label} requires entries must be Connection values, got {requirement!r}")
    providers = [requirement.provider for requirement in requirements]
    duplicates = sorted({provider for provider in providers if providers.count(provider) > 1})
    if duplicates:
        raise ValueError(f"{owner_label} requires more than one connection to: {', '.join(duplicates)}")
    return requirements


@dataclass(frozen=True, slots=True)
class MissingConnection:
    """An unmet connection requirement, shaped for a connect or reconnect prompt."""

    provider_id: str
    provider_display_name: str
    owner: ConnectionRequirementOwner
    capabilities: tuple[str, ...]
    reason: MissingConnectionReason
    connection_id: str | None
    account_label: str | None

    def to_dict(self) -> dict[str, Any]:
        """The prompt's wire shape. ``capabilities`` is space-separated, like an OAuth ``scope``, so the shape stays
        flat enough to survive the tool error envelope's nesting limit."""
        return {
            "provider_id": self.provider_id,
            "provider_display_name": self.provider_display_name,
            "owner": self.owner,
            "capabilities": " ".join(self.capabilities),
            "reason": self.reason,
            "connection_id": self.connection_id,
            "account_label": self.account_label,
        }


_REASON_PHRASES: dict[MissingConnectionReason, str] = {
    "not_connected": "Connect your {provider} account",
    "needs_reauth": "Reconnect your {provider} account",
    "missing_capabilities": "Grant your {provider} account the access this needs",
    "disabled": "Your {provider} connection is turned off; ask a workspace admin",
    "no_personal_account": "Sign in to AgentFlow to connect your {provider} account",
    "provider_disabled": "{provider} is not available in this workspace",
}


class ConnectionRequiredError(ToolError):
    """A tool call cannot run until the listed connections are made or repaired."""

    def __init__(self, *, tool_name: str, missing: tuple[MissingConnection, ...]) -> None:
        if not missing:
            raise ValueError("ConnectionRequiredError requires at least one missing connection")
        self.missing = missing
        prompts = "; ".join(
            _REASON_PHRASES[item.reason].format(provider=item.provider_display_name) for item in missing
        )
        super().__init__(
            f"{prompts} to use {tool_name}.",
            tool_name=tool_name,
            details={"connection_required": [item.to_dict() for item in missing]},
            is_retryable=False,
            error_type=CONNECTION_REQUIRED_ERROR_TYPE,
        )


__all__ = [
    "CONNECTION_REQUIRED_ERROR_TYPE",
    "Connection",
    "ConnectionRequiredError",
    "MissingConnection",
    "MissingConnectionReason",
    "normalize_connection_requirements",
]
