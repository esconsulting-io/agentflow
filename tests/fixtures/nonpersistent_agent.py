"""Admission boundary for component tests whose persistence is already entirely mocked."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from unittest.mock import AsyncMock, patch

import pytest

from framework.prompts.block_registry import prompt_block_registry


class _NoPersistenceSession:
    def begin(self):
        return nullcontext()


@contextmanager
def nonpersistent_agent_admission() -> Iterator[None]:
    """Issue no run or writer authority; unexpected SQL has no execution API."""
    with (
        patch(
            "framework.services.response_write_fences.standalone_conversation_writer",
            new=lambda **_kwargs: nullcontext(),
        ),
        patch(
            "framework.agents.agent.get_async_session",
            new=lambda: nullcontext(_NoPersistenceSession()),
        ),
        patch(
            "framework.services.response_write_fences.fence_generated_writer_in_session",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.services.conversation_system_prompts.load_conversation_system_prompt",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.services.conversation_system_prompts.core_memory_withdrawal_revision",
            new=AsyncMock(return_value="no-withdrawals"),
        ),
        patch(
            "framework.services.conversation_system_prompts.load_latest_root_system_prompt",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.services.conversation_system_prompts.store_conversation_system_prompt",
            new=AsyncMock(side_effect=lambda _conversation_id, _scope_key, prompt: prompt),
        ),
    ):
        yield


@pytest.fixture
def no_prompt_block_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent runs without a database: no dynamic prompt block renders and no conversation has a stored prompt."""
    monkeypatch.setattr(
        "framework.services.conversation_system_prompts.core_memory_withdrawal_revision",
        AsyncMock(return_value="no-withdrawals"),
    )
    monkeypatch.setattr("framework.execution.request_preparation.load_prompt_configs", AsyncMock(return_value={}))
    monkeypatch.setattr("framework.prompts.db_blocks.load_db_prompt_blocks", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompt_block_registry, "build_blocks", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "framework.services.conversation_system_prompts.load_conversation_system_prompt", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "framework.services.conversation_system_prompts.load_latest_root_system_prompt", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "framework.services.conversation_system_prompts.store_conversation_system_prompt",
        AsyncMock(side_effect=lambda _conversation_id, _scope_key, prompt: prompt),
    )
