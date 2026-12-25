"""Whether a member's connected accounts meet connection requirements.

``unmet_reason`` is the single rule for whether one stored connection satisfies one requirement; tool binding and
the availability endpoint both use it. ``agent_connection_availability`` answers, for a member and the tools an
agent can call, which provider accounts are usable and why the others are not, with one connections query however
many tools or providers are involved.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.connections.requirements import Connection, MissingConnectionOwner, MissingConnectionReason
from agentflow_core.connections.store import ConnectionRecord, default_user_connections
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS, connection_provider_display_name


class _ConnectionTool(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def connection_requirements(self) -> tuple[Connection, ...]: ...


def unmet_reason(
    capabilities: Iterable[str], record: ConnectionRecord | None, *, provider_registered: bool
) -> MissingConnectionReason | None:
    """Why ``record`` (the member's default account, if any) cannot serve ``capabilities``; ``None`` when it can.

    A provider the deployment no longer offers is unavailable whatever the member has stored.
    """
    if not provider_registered:
        return "provider_disabled"
    if record is None or record.status == "revoked":
        return "not_connected"
    if record.status == "needs_reauth":
        return "needs_reauth"
    if record.status == "disabled":
        return "disabled"
    if not set(capabilities) <= set(record.granted_capabilities):
        return "missing_capabilities"
    return None


@dataclass(frozen=True, slots=True)
class ConnectionAvailability:
    """One provider account the agent's tools need, and whether the member's default account serves them all."""

    provider_id: str
    provider_display_name: str
    owner: MissingConnectionOwner
    capabilities: tuple[str, ...]
    tool_names: tuple[str, ...]
    reason: MissingConnectionReason | None
    connection_id: str | None
    account_label: str | None

    @property
    def available(self) -> bool:
        return self.reason is None


@dataclass(slots=True)
class _ProviderNeed:
    owner: MissingConnectionOwner
    capabilities: set[str]
    tool_names: set[str]


def _needs_by_provider(tools: Iterable[_ConnectionTool]) -> dict[str, _ProviderNeed]:
    needs: dict[str, _ProviderNeed] = {}
    for tool in tools:
        for requirement in tool.connection_requirements:
            if requirement.owner != "user":
                continue
            need = needs.setdefault(requirement.key, _ProviderNeed(owner="user", capabilities=set(), tool_names=set()))
            need.capabilities.update(requirement.capabilities)
            need.tool_names.add(tool.name)
    return needs


def _capability_order(provider_id: str, capabilities: set[str]) -> tuple[str, ...]:
    manifest = CONNECTION_PROVIDERS.get(provider_id)
    if manifest is None:
        return tuple(sorted(capabilities))
    spec = manifest.connection
    if spec is None:
        raise ValueError(f"Provider {provider_id!r} has no connection section")
    return tuple(capability.name for capability in spec.capabilities if capability.name in capabilities)


async def agent_connection_availability(
    session: AsyncSession, *, owner_user_id: str, tools: Iterable[_ConnectionTool]
) -> list[ConnectionAvailability]:
    """Availability of every member account ``tools`` require, ordered by provider id.

    Workspace keys (``owner="workspace"`` requirements) are an admin's setup, not a member's connection, and are
    not reported here.

    Requirements are merged per provider: the member's default account must hold every capability any of the
    tools needs. A provider the deployment no longer offers is reported as ``provider_disabled`` without reading
    its accounts. Reads the member's default accounts in one query; none when no enabled provider is required.
    """
    needs = _needs_by_provider(tools)
    if not needs:
        return []
    provider_ids = tuple(sorted(needs))
    registered = tuple(provider_id for provider_id in provider_ids if provider_id in CONNECTION_PROVIDERS)
    records = (
        await default_user_connections(session, owner_user_id=owner_user_id, provider_ids=registered)
        if registered
        else {}
    )
    availability: list[ConnectionAvailability] = []
    for provider_id in provider_ids:
        need = needs[provider_id]
        record = records.get(provider_id)
        availability.append(
            ConnectionAvailability(
                provider_id=provider_id,
                provider_display_name=connection_provider_display_name(provider_id),
                owner=need.owner,
                capabilities=_capability_order(provider_id, need.capabilities),
                tool_names=tuple(sorted(need.tool_names)),
                reason=unmet_reason(need.capabilities, record, provider_registered=provider_id in registered),
                connection_id=record.id if record is not None else None,
                account_label=record.label if record is not None else None,
            )
        )
    return availability


__all__ = ["ConnectionAvailability", "agent_connection_availability", "unmet_reason"]
