"""Workspace access is shared by bots; personal account connections are optional."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import (
    SlackBot,
    SlackInstallation,
    SlackUserLink,
    SlackWorkspaceAccess,
    UserBudgetConfig,
)
from agentflow_core.identity.display import ProfileObservation, record_profiles
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.slack.identity import slack_bot_identity, slack_member_identity
from agentflow_core.slack.stream_sink import _call_slack_api, _ensure_ok
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope


class SlackWorkspaceAccessError(ValueError):
    """A member cannot use workspace-funded bots."""


@dataclass(frozen=True)
class SlackWorkspaceMember:
    principal_id: str
    email: str | None
    display_name: str


class SlackWorkspaceAccessService:
    async def matching_principal(
        self, *, tenant_id: str, team_id: str, user_id: str, email: str | None, session: AsyncSession | None = None
    ) -> str | None:
        """Reuse one established email identity, respecting deliberate disconnects."""
        if email is None:
            return None
        async with tenant_context(tenant_id):
            db = await get_database()
            async with session_scope(db, session) as scoped:
                existing = await scoped.scalar(
                    select(SlackUserLink.id)
                    .where(
                        SlackUserLink.slack_team_id == team_id,
                        SlackUserLink.slack_user_id == user_id,
                    )
                    .limit(1)
                )
                if existing is not None:
                    return None
                principals = (
                    await scoped.scalars(
                        select(SlackUserLink.principal_id)
                        .where(
                            SlackUserLink.live(),
                            func.lower(SlackUserLink.email) == email.lower(),
                        )
                        .distinct()
                        .limit(2)
                    )
                ).all()
                return principals[0] if len(principals) == 1 else None

    async def enabled(self, *, tenant_id: str, team_id: str, session: AsyncSession | None = None) -> bool:
        """Whether the workspace admits unlinked members; a caller's ``session`` must belong to ``tenant_id``."""
        query = select(SlackWorkspaceAccess.enabled).where(SlackWorkspaceAccess.slack_team_id == team_id)
        if session is not None:
            return bool(await session.scalar(query))
        async with tenant_context(tenant_id):
            db = await get_database()
            async with session_scope(db, None) as owned_session:
                return bool(await owned_session.scalar(query))

    async def set_enabled(
        self, *, tenant_id: str, team_id: str, enabled: bool, updated_by: str, session: AsyncSession | None = None
    ) -> None:
        async with tenant_context(tenant_id):
            db = await get_database()
            async with write_scope(db, session) as scoped:
                statement = insert(SlackWorkspaceAccess).values(
                    slack_team_id=team_id,
                    enabled=enabled,
                    updated_by_user_id=updated_by,
                )
                await scoped.execute(
                    statement.on_conflict_do_update(
                        index_elements=[SlackWorkspaceAccess.slack_team_id],
                        set_={
                            "enabled": enabled,
                            "updated_by_user_id": updated_by,
                            "updated_at": statement.excluded.updated_at,
                        },
                    )
                )
                if enabled:
                    bots = (
                        await scoped.execute(
                            select(SlackBot.id, SlackBot.name)
                            .join(
                                SlackInstallation,
                                SlackInstallation.bot_id == SlackBot.id,
                            )
                            .where(SlackInstallation.slack_team_id == team_id, SlackBot.is_active)
                        )
                    ).all()
                    identities = [(slack_bot_identity(tenant_id, bot.id).user_id, bot.name) for bot in bots]
                    if identities:
                        await scoped.execute(
                            insert(UserBudgetConfig)
                            .values(
                                [
                                    {
                                        "user_id": principal_id,
                                        "monthly_budget_usd": None,
                                        "updated_by_user_id": updated_by,
                                    }
                                    for principal_id, _ in identities
                                ]
                            )
                            .on_conflict_do_nothing(index_elements=[UserBudgetConfig.user_id])
                        )
                        await record_profiles(
                            scoped,
                            [
                                ProfileObservation(
                                    tenant_name=tenant_id,
                                    principal_id=principal_id,
                                    scope_partition_key=canonical_scope_partition(tenant_id, []),
                                    display_name=f"{name} (Slack bot)",
                                    source="verified_auth",
                                    observed_at=utc_now_aware(),
                                )
                                for principal_id, name in identities
                            ],
                        )

    async def verify_member(self, *, slack_client: Any, team_id: str, user_id: str) -> SlackWorkspaceMember:
        identity = slack_member_identity(team_id, user_id)
        result = _ensure_ok(await _call_slack_api(slack_client, "users.info", user=user_id))
        member = result.get("user")
        if not isinstance(member, dict) or member.get("id") != user_id or member.get("team_id") != team_id:
            raise SlackWorkspaceAccessError("Only members of this Slack workspace can use its bots.")
        if member.get("deleted") is not False or member.get("is_bot") is not False:
            raise SlackWorkspaceAccessError("Workspace bot access requires an active human Slack member.")
        if any(
            member.get(flag) is True
            for flag in ("deleted", "is_bot", "is_app_user", "is_restricted", "is_ultra_restricted")
        ):
            raise SlackWorkspaceAccessError("Workspace bot access is available to active full members only.")
        profile = member.get("profile")
        if not isinstance(profile, dict):
            raise SlackWorkspaceAccessError("Slack did not return this member's profile.")
        name = profile.get("real_name") or profile.get("display_name") or member.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SlackWorkspaceAccessError("Slack did not return this member's name.")
        email = profile.get("email")
        return SlackWorkspaceMember(identity.user_id, email if isinstance(email, str) else None, name)
