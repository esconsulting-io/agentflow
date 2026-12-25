"""Store a one-to-one active workspace identity link for both Slack linking flows."""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import ReturningInsert

from agentflow_core.database._sqlstate import constraint_name
from agentflow_core.database.migration_models import SlackUserLink
from agentflow_core.utils.datetime_utils import utc_now_aware

# The archived_at index and, until the contract revision drops it, the is_active index cover the same rows.
_LIVE_PRINCIPAL_INDEXES = frozenset({"uq_slack_user_links_live_principal", "uq_slack_user_links_active_principal"})


class WorkspaceIdentityConflict(ValueError):
    """This Slack user or principal is already bound to another active identity."""


async def _upsert_link(session: AsyncSession, upsert: ReturningInsert[tuple[SlackUserLink]]) -> SlackUserLink | None:
    try:
        async with session.begin_nested():
            return await session.scalar(upsert)
    except IntegrityError as exc:
        if constraint_name(exc) not in _LIVE_PRINCIPAL_INDEXES:
            raise
        raise WorkspaceIdentityConflict from exc


async def bind_workspace_identity(
    session: AsyncSession,
    *,
    team_id: str,
    slack_user_id: str,
    principal_id: str,
    linked_by: str | None,
    refresh_profile: bool = False,
    email: str | None = None,
    display_name: str | None = None,
) -> SlackUserLink:
    profile = {"email": email, "display_name": display_name, "linked_by_user_id": linked_by}
    now = utc_now_aware()
    statement = insert(SlackUserLink).values(
        slack_team_id=team_id,
        slack_user_id=slack_user_id,
        principal_id=principal_id,
        **profile,
        updated_at=now,
    )
    upsert = statement.on_conflict_do_update(
        index_elements=[SlackUserLink.slack_team_id, SlackUserLink.slack_user_id],
        index_where=SlackUserLink.live(),
        # Exact concurrent retries converge. A different principal can never take this row.
        where=SlackUserLink.principal_id == statement.excluded.principal_id,
        set_={"updated_at": now, **(profile if refresh_profile else {})},
    ).returning(SlackUserLink)
    try:
        link = await _upsert_link(session, upsert)
    except WorkspaceIdentityConflict:
        # ON CONFLICT watches only the Slack-user index, so an exact retry that inserts at the same moment can be
        # refused by the principal index instead. The other insert has committed by now: the same link converges on
        # its row, and a principal linked to another Slack user is refused again.
        link = await _upsert_link(session, upsert)
    if link is None:
        raise WorkspaceIdentityConflict
    return link
