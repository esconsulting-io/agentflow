"""Retrieval timeout contract — fail loud, no soft empty success."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.exceptions import ToolError
from tools.internal import retrieval as retrieval_module

pytestmark = [
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.asyncio,
]


async def test_tool_level_timeout_raises_retrieval_timeout():
    """Outer timeout_manager timeout must raise ToolError, not empty RetrievalResult.

    Deletion test: restore soft-success RetrievalResult(results=[]) → this fails.
    """
    with (
        patch.object(
            retrieval_module,
            "_get_available_kbs",
            new=AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
        ),
        patch.object(
            retrieval_module.timeout_manager,
            "execute_with_timeout",
            new=AsyncMock(side_effect=asyncio.TimeoutError("Search timed out")),
        ),
        pytest.raises(ToolError, match="timed out") as exc_info,
    ):
        async for _ in retrieval_module.retrieval(query="docs"):
            pass

    assert exc_info.value.error_type == "RETRIEVAL_TIMEOUT"
    assert exc_info.value.is_retryable is True
