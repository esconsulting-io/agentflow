"""The per-agent ``max_reflection_attempts`` default has one source of truth.

``DEFAULT_MAX_REFLECTION_ATTEMPTS`` (config/settings.py) is the single value the
ORM column default, the baseline migration ``server_default``, tenant bootstrap,
the sub-agent service, and the agent-catalog upsert all resolve to. These tests
pin that reconciliation so the literal ``3`` cannot creep back into one path and
silently diverge from the runtime default.
"""

from pathlib import Path
import re

import pytest

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS
from framework.database.migration_models import Agent

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_REPO_ROOT = Path(__file__).resolve().parents[3]


def test_default_matches_baseline_migration_server_default():
    """The constant must equal the baseline schema ``server_default`` so no
    behavior-changing migration is needed to reconcile code and DB."""
    baseline = (_REPO_ROOT / "migrations" / "versions" / "0001_baseline_schema.py").read_text()
    match = re.search(r'max_reflection_attempts".*?server_default="(\d+)"', baseline)
    assert match is not None, "baseline migration must declare a server_default for max_reflection_attempts"
    assert int(match.group(1)) == DEFAULT_MAX_REFLECTION_ATTEMPTS


def test_orm_column_default_uses_the_constant():
    """The ORM column default resolves to the constant, not a literal."""
    assert Agent.__table__.c.max_reflection_attempts.default.arg == DEFAULT_MAX_REFLECTION_ATTEMPTS


def test_runtime_default_paths_do_not_hardcode_three():
    """The bootstrap / sub-agent-service / catalog paths must reference the
    constant rather than re-hardcoding ``3``."""
    for relative in (
        "framework/bootstrap/tenant_bootstrap.py",
        "framework/services/subagent_service.py",
        "framework/database/_agent_catalog_mixin.py",
    ):
        source = (_REPO_ROOT / relative).read_text()
        assert "DEFAULT_MAX_REFLECTION_ATTEMPTS" in source, f"{relative} must reference the shared default constant"
        assert not re.search(r"max_reflection_attempts[^)\n]*\b3\b", source), (
            f"{relative} must not re-hardcode max_reflection_attempts=3"
        )
