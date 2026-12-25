"""Slack owns its bot roster and display projection for tenant reporting."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from agentflow_core.database.migration_models import SlackBot
from agentflow_core.identity.channel_reporting import ChannelReportingSource
from agentflow_core.slack.identity import slack_bot_identity
from agentflow_core.utils.principal_ref import SLACK_BOT_PROVIDER

SLACK_REPORTING_SOURCE = ChannelReportingSource(
    provider=SLACK_BOT_PROVIDER,
    id_parameter="slack_ids",
    statement=sa.select(SlackBot.id, SlackBot.name, sa.literal(SLACK_BOT_PROVIDER).label("provider")).where(
        sa.or_(
            sa.and_(sa.bindparam("include_roster", type_=sa.Boolean), SlackBot.is_active),
            SlackBot.id == sa.any_(sa.bindparam("slack_ids", type_=ARRAY(UUID(as_uuid=True)))),
        )
    ),
    identity=slack_bot_identity,
)
