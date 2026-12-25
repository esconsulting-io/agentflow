"""Teams owns its bot roster and display projection for tenant reporting."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from agentflow_core.database.migration_models import TeamsBot
from agentflow_core.identity.channel_reporting import ChannelReportingSource
from agentflow_core.teams.identity import teams_bot_identity
from agentflow_core.utils.principal_ref import TEAMS_BOT_PROVIDER

TEAMS_REPORTING_SOURCE = ChannelReportingSource(
    provider=TEAMS_BOT_PROVIDER,
    id_parameter="teams_ids",
    statement=sa.select(TeamsBot.id, TeamsBot.name, sa.literal(TEAMS_BOT_PROVIDER).label("provider")).where(
        sa.or_(
            sa.and_(sa.bindparam("include_roster", type_=sa.Boolean), TeamsBot.enabled),
            TeamsBot.id == sa.any_(sa.bindparam("teams_ids", type_=ARRAY(UUID(as_uuid=True)))),
        )
    ),
    identity=teams_bot_identity,
    display_suffix=" (Teams bot)",
)
