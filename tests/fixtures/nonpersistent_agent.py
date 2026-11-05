"""Admission boundary for component tests whose persistence is already entirely mocked."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from unittest.mock import AsyncMock, patch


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
            "framework.database.connection.get_async_session",
            new=lambda: nullcontext(_NoPersistenceSession()),
        ),
        patch(
            "framework.services.response_write_fences.fence_generated_writer_in_session",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield
