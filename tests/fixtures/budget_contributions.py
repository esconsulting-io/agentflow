"""Register extension budget contributions for one test and put the previous ones back afterwards."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from agentflow_core.budget import contributions as budget_context


@pytest.fixture
def restored_budget_contributions() -> Iterator[None]:
    """Let a test call the public ``register_budget_*`` functions; every registration is undone when it ends."""
    snapshot = budget_context.snapshot_budget_contributions()
    try:
        yield
    finally:
        budget_context.restore_budget_contributions(snapshot)
