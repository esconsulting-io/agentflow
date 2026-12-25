"""Regression coverage for eval data ownership selection."""

from agentflow_core.identity.principal import local_dev_principal_ref
from scripts.eval.seed_demo_data import _resolve_user_id


def test_dev_bypass_seed_owner_matches_local_auth_principal() -> None:
    """The seed must write rows that the local bypass principal can read."""
    assert _resolve_user_id(user_id=None, owner_mode="dev-bypass") == local_dev_principal_ref().user_id
