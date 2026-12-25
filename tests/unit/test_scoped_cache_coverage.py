from datetime import date, datetime, timezone

import pytest

from agentflow_core.budget import contributions
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.extensions import AgentFlowAPI, register_scoped_cache_coverage
from tests.fixtures.budget_contributions import restored_budget_contributions  # noqa: F401 - pytest fixture


@pytest.mark.usefixtures("restored_budget_contributions")
def test_coverage_is_exact_provider_specific_and_single_owner():
    declare = AgentFlowAPI().budgets.scoped_cache_coverage
    for invalid in ("2026-01-01", datetime(2026, 1, 1, tzinfo=timezone.utc), None):
        with pytest.raises(ExtensionContributionError, match="must be a date"):
            declare("places", recorded_since=invalid)
    start = date(2026, 1, 1)
    with pytest.raises(ExtensionContributionError, match="exact provider ID"):
        declare(" places", recorded_since=start)
    register_scoped_cache_coverage("places", recorded_since=start)
    with pytest.raises(ExtensionContributionError, match="already registered"):
        declare("places", recorded_since=start)
    assert contributions.scoped_cache_recorded_since("places") == start
    assert contributions.scoped_cache_recorded_since("other") is None
