"""A value the application installs once at startup and framework code reads afterwards.

Framework code must not import application code, so the app hands its entry points (job processors, turn runners,
handler factories) to the framework while it starts. A ``StartupSlot`` is that hand-over point: ``set`` during
startup, ``get`` at the call site (it raises the slot's own message when startup never registered one), and
``override`` to swap the value for the duration of a block in tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Generic, TypeVar

T = TypeVar("T")


class StartupSlot(Generic[T]):
    """Holds one startup-registered value; ``value`` is ``None`` until startup sets it."""

    __slots__ = ("_missing", "value")

    def __init__(self, *, missing: str) -> None:
        self._missing = missing
        self.value: T | None = None

    def set(self, value: T | None) -> None:
        self.value = value

    def get(self) -> T:
        """The registered value; ``RuntimeError`` with the slot's message when none is registered."""
        if self.value is None:
            raise RuntimeError(self._missing)
        return self.value

    @contextmanager
    def override(self, value: T | None) -> Iterator[None]:
        """Install ``value`` inside the block, then restore the previous one."""
        previous, self.value = self.value, value
        try:
            yield
        finally:
            self.value = previous
