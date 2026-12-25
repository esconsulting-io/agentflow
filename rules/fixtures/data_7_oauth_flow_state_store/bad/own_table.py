import sqlalchemy as sa

from agentflow_core.database.base import Base
from agentflow_core.database.migration_models import OAuthFlowState  # expect: DATA-7/oauth-flow-state-store


class GithubOAuthState(Base):
    __tablename__ = "github_oauth_states"  # expect: DATA-7/oauth-flow-state-store


SWEEP = sa.text("DELETE FROM oauth_flow_states WHERE expires_at < now()")  # expect: DATA-7/oauth-flow-state-store


def pending(session):
    return session.get(OAuthFlowState, "x")  # expect: DATA-7/oauth-flow-state-store
