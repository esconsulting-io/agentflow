from __future__ import annotations

import pytest

from agentflow_core.database.bounded_transaction import TimeoutProfile, statement_lock_wait


def test_every_profile_has_distinct_bounds() -> None:
    # Enum members with equal values alias each other, which would silently merge two profiles.
    assert len({profile.value for profile in TimeoutProfile}) == len(TimeoutProfile.__members__)


def test_statement_lock_wait_needs_a_lock_bound() -> None:
    with pytest.raises(ValueError, match="sets no lock bound"):
        statement_lock_wait(TimeoutProfile.FAST_READ)
