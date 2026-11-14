"""Process-wide slot for a capability that exactly one provider may own."""

from __future__ import annotations

from abc import ABC, abstractmethod
import threading
from typing import Generic, TypeVar

ProviderT = TypeVar("ProviderT")


class SingleProviderRegistry(ABC, Generic[ProviderT]):
    """Thread-safe holder for one registered provider.

    Subclasses define what a valid provider is and which error a second
    registration raises. Any second registration fails, including the same
    object, so composition order can never silently select the owner.
    """

    def __init__(self) -> None:
        self._provider: ProviderT | None = None
        self._lock = threading.RLock()

    @abstractmethod
    def _check(self, provider: object) -> None:
        """Raise when ``provider`` does not satisfy this registry's contract."""

    @abstractmethod
    def _duplicate_error(self) -> Exception:
        """Return the error raised when a provider is already registered."""

    def register(self, provider: ProviderT) -> None:
        self._check(provider)
        with self._lock:
            if self._provider is not None:
                raise self._duplicate_error()
            self._provider = provider

    def get(self) -> ProviderT | None:
        with self._lock:
            return self._provider

    def snapshot(self) -> ProviderT | None:
        return self.get()

    def restore(self, provider: ProviderT | None) -> None:
        with self._lock:
            self._provider = provider


__all__ = ["SingleProviderRegistry"]
