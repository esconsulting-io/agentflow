from __future__ import annotations

from datetime import datetime, timezone

import pytest

from framework.database.base import PromptBlockData

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_prompt_block_data_accepts_previous_snapshot_payload() -> None:
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    previous = {
        "description": "before",
        "body": "old body",
        "enabled": True,
    }

    block = PromptBlockData(
        id="block-id",
        name="company_context",
        description="after",
        message="message",
        type="dynamic",
        mode="prepend",
        scope="system",
        tags=[],
        order=None,
        ttl=None,
        agents=["MainAgent"],
        body="new body",
        previous=previous,
        enabled=True,
        created_by_user_id="user-1",
        created_at=now,
        updated_at=now,
    )

    assert block.previous == previous
