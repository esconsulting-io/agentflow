"""Budget warning preflight reads stored caps and recorded spend from a real tenant database."""

from decimal import Decimal

import pytest

from framework.services import budget_warning_service
from framework.services.tenant_config_service import set_tenant_monthly_budget
from framework.services.user_budget_service import set_user_monthly_budget
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_preflight_reports_remaining_percent_from_stored_caps(processing_tenant):
    user_id = canonical_test_user_id("budget-warning-preflight")
    await set_tenant_monthly_budget(25.0, updated_by=user_id)
    await set_user_monthly_budget(user_id, Decimal("17.8"), updated_by=user_id)

    preflight = await budget_warning_service.capture_preflight(processing_tenant, user_id)

    assert preflight is not None
    assert preflight.tenant_remaining_percent == 100.0
    assert preflight.user_remaining_percent == 100.0
