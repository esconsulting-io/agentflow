"""Tenant-scoped Teams bot settings and trusted sender enrollment."""

from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from framework.database.connection import get_database
from framework.database.migration_models import Agent, TeamsBot, TeamsUserLink
from framework.domain_errors import DomainOperationError
from framework.services.agent_catalog_service import get_active_agent_catalog_entry
from framework.teams.models import TeamsBotSettings, TeamsBotView
from framework.utils.encryption import get_encryption_service


async def list_bots(*, agent_id: str, principal_id: str, limit: int | None = None) -> list[TeamsBotView]:
    """The agent's Teams bots by name, with the principal's account link; at most ``limit`` when given."""
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                sa.select(TeamsBot, TeamsUserLink.principal_id, TeamsUserLink.email)
                .outerjoin(
                    TeamsUserLink,
                    sa.and_(TeamsUserLink.bot_id == TeamsBot.id, TeamsUserLink.principal_id == principal_id),
                )
                .where(TeamsBot.agent_id == agent_id)
                .order_by(TeamsBot.name, TeamsBot.id)
                .limit(limit)
            )
        ).all()
        return [
            TeamsBotView(
                id=bot.id,
                agent_id=bot.agent_id,
                name=bot.name,
                microsoft_tenant_id=bot.microsoft_tenant_id,
                client_id=bot.client_id,
                configured=bool(bot.encrypted_client_secret),
                enabled=bot.enabled,
                thread_replies_enabled=bot.thread_replies_enabled,
                account_connected=linked is not None,
                account_email=email,
            )
            for bot, linked, email in rows
        ]


async def save_bot(settings: TeamsBotSettings) -> UUID:
    db = await get_database()
    async with db.async_session_factory() as session:
        if await session.scalar(sa.select(Agent.id).where(Agent.id == settings.agent_id)) is None:
            raise DomainOperationError("not_found", "Agent not found")
        existing = await session.scalar(
            sa.select(TeamsBot).where(TeamsBot.agent_id == settings.agent_id).with_for_update()
        )
        if existing and (
            existing.client_id != settings.client_id or existing.microsoft_tenant_id != settings.microsoft_tenant_id
        ):
            raise DomainOperationError(
                "conflict", "Disable and remove the existing Teams connection before changing its identity."
            )
        secret = settings.client_secret
        if secret is not None and not secret.get_secret_value().strip():
            raise DomainOperationError("validation", "The client secret cannot be blank.")
        if not existing and (secret is None or not secret.get_secret_value().strip()):
            raise DomainOperationError("validation", "A client secret is required for the first connection.")
        values = settings.model_dump(exclude={"client_secret"})
        values["id"] = existing.id if existing else uuid4()
        if secret is not None:
            values["encrypted_client_secret"] = get_encryption_service().encrypt(secret.get_secret_value())
        elif existing is not None:
            values["encrypted_client_secret"] = existing.encrypted_client_secret
        statement = insert(TeamsBot).values(**values)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["agent_id"],
                set_={
                    key: statement.excluded[key]
                    for key in ("name", "encrypted_client_secret", "enabled", "thread_replies_enabled")
                },
            )
        )
        await session.commit()
        return values["id"]


async def get_bot(bot_id: UUID) -> TeamsBot:
    db = await get_database()
    async with db.async_session_factory() as session:
        bot = await session.get(TeamsBot, bot_id)
        if bot is None or not bot.enabled:
            raise DomainOperationError("not_found", "Teams bot connection is unavailable")
        return bot


async def enroll_current_user(*, bot_id: UUID, principal_id: str, email: str) -> None:
    bot = await get_bot(bot_id)
    agent = await get_active_agent_catalog_entry(bot.agent_id)
    if not agent.config.available:
        raise DomainOperationError("conflict", "This agent is unavailable.")
    db = await get_database()
    async with db.async_session_factory() as session:
        statement = insert(TeamsUserLink).values(bot_id=bot_id, principal_id=principal_id, email=email.casefold())
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["bot_id", "principal_id"],
                set_={"email": statement.excluded.email, "microsoft_user_id": None},
            )
        )
        await session.commit()


async def resolve_linked_user(*, bot_id: UUID, microsoft_user_id: UUID, verified_email: str) -> str | None:
    db = await get_database()
    async with db.async_session_factory() as session:
        link = await session.scalar(
            sa.select(TeamsUserLink)
            .where(
                TeamsUserLink.bot_id == bot_id,
                TeamsUserLink.email == verified_email.casefold(),
            )
            .with_for_update()
        )
        if link is None or (link.microsoft_user_id is not None and link.microsoft_user_id != microsoft_user_id):
            return None
        link.microsoft_user_id = microsoft_user_id
        await session.commit()
        return link.principal_id
