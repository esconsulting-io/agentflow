"""Shared isolation for LLM protocol component tests.

The canonical admission manager has focused unit and PostgreSQL/Redis tests.
Protocol suites mock provider I/O and should not require local budget services.
"""

from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def isolate_canonical_budget_gate():
    with (
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=AsyncMock()),
        patch("framework.llm.litellm_service.arm_provider_dispatch_accounting", new=AsyncMock(return_value=None)),
    ):
        yield
