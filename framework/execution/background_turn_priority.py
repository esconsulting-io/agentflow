"""Background root turns yield to admitted foreground runs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from framework.database.connection import get_database
from framework.database.conversation_read_store import ConversationReadStore


class BackgroundTurnDeferred(Exception):
    """A background turn yielded; its durable job is deferred, not failed."""


@dataclass(frozen=True)
class _BackgroundTurn:
    root_call_id: str
    conversation_id: str


_background_turn: ContextVar[_BackgroundTurn | None] = ContextVar("background_turn_priority", default=None)


@contextmanager
def background_turn_priority(*, root_call_id: str, conversation_id: str) -> Iterator[None]:
    token = _background_turn.set(_BackgroundTurn(root_call_id, conversation_id))
    try:
        yield
    finally:
        _background_turn.reset(token)


async def yield_to_foreground(*, call_id: str) -> None:
    """Raise before a background root agent's next model call once a foreground run is admitted.

    Only the background turn's own root agent yields; inherited contexts of
    other invocations keep running.
    """
    turn = _background_turn.get()
    if turn is None or turn.root_call_id != call_id:
        return
    if await ConversationReadStore(await get_database()).has_active_foreground_conversation_run(turn.conversation_id):
        raise BackgroundTurnDeferred("Background turn deferred for an admitted foreground run")


__all__ = ["BackgroundTurnDeferred", "background_turn_priority", "yield_to_foreground"]
