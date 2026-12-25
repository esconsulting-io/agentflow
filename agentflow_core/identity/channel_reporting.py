"""Bulk display-only reporting for channel-owned service principals."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from agentflow_core.identity.display import PrincipalDisplay
from agentflow_core.tenant_scope import CURRENT_TENANT
from agentflow_core.utils.principal_ref import PrincipalRef, parse_canonical_principal_id


@dataclass(frozen=True)
class ChannelReportingSource:
    provider: str
    id_parameter: str
    statement: Select
    identity: Callable[[str, UUID], PrincipalRef]
    display_suffix: str = ""


async def load_channel_principal_displays(
    session: AsyncSession,
    *,
    tenant: str,
    principal_ids: Sequence[str],
    sources: Sequence[ChannelReportingSource],
    include_roster: bool = False,
) -> dict[str, PrincipalDisplay]:
    """One read regardless of roster/ID count; no writes, profile calls or owned sessions.

    The caller authorizes roster expansion. Explicit IDs can resolve inactive
    bots but must match this tenant's canonical channel identity exactly.
    """
    if CURRENT_TENANT.get() != tenant:
        raise PermissionError("Channel reporting requires the authenticated tenant database")
    if not sources:
        return {}
    by_provider = {source.provider: source for source in sources}
    parameters = {source.id_parameter: [] for source in sources}
    for principal_id in dict.fromkeys(principal_ids):
        if not principal_id.startswith("afp:v1:service:"):
            continue
        identity = parse_canonical_principal_id(principal_id)
        source = by_provider.get(identity.provider)
        if source is None:
            continue
        try:
            bot_id = UUID(identity.subject)
        except ValueError:
            continue
        if source.identity(tenant, bot_id).user_id == principal_id:
            parameters[source.id_parameter].append(bot_id)
    if not include_roster and not any(parameters.values()):
        return {}
    bots = sa.union_all(*(source.statement for source in sources)).subquery()
    rows = await session.execute(
        sa.select(bots).order_by(bots.c.provider, bots.c.id), {"include_roster": include_roster, **parameters}
    )
    displays = {}
    for row in rows.mappings():
        source = by_provider[row["provider"]]
        principal_id = source.identity(tenant, row["id"]).user_id
        displays[principal_id] = PrincipalDisplay(
            principal_id=principal_id,
            kind="service",
            display_name=row["name"] + source.display_suffix,
            profile_status="known",
        )
    return displays
