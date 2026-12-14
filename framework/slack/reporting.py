"""Slack owns its bot roster and display projection for tenant reporting."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from framework.database.migration_models import SlackBot
from framework.identity.channel_reporting import ChannelReportingSource
from framework.identity.principal import SLACK_BOT_PROVIDER
from framework.slack.identity import slack_bot_identity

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
