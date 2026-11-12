from __future__ import annotations

import pytest

from tests.fixtures.prompt_blocks import prompt_block_row

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_prompt_block_data_accepts_previous_snapshot_payload() -> None:
    previous = {
        "description": "before",
        "body": "old body",
        "available": True,
    }

    block = prompt_block_row(
        "company_context",
        type="dynamic",
        description="after",
        agents=["MainAgent"],
        body="new body",
        previous=previous,
        created_by_user_id="user-1",
    )

    assert block.previous == previous
