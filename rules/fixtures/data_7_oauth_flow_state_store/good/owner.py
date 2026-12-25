# path: agentflow_core/oauth/flow_states.py
import sqlalchemy as sa

from agentflow_core.database.migration_models import OAuthFlowState

SWEEP = sa.text("DELETE FROM oauth_flow_states WHERE expires_at < statement_timestamp()")


def key(state_hash: str):
    return OAuthFlowState.state_hash == state_hash
