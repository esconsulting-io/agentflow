"""Budget settings show the same saved default that admission enforces."""

from decimal import Decimal

import pytest

from app.endpoints.budget import _user_budget_payload


@pytest.mark.asyncio
@pytest.mark.parametrize("override,expected", [(None, "47"), (12.0, "12")])
async def test_user_budget_payload_uses_policy_default_or_explicit_override(override, expected):
    result = await _user_budget_payload("human-user", override, tenant_cap_usd=2000, user_default_usd=Decimal("47"))
    assert result.user_cap_usd == Decimal(expected)
    assert result.tenant_cap_usd == Decimal("2000")
