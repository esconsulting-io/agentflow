"""Required database host surface, erased at runtime so mixins inherit no implementation."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from abc import ABC, abstractmethod

    from framework.database.tenant_registry import SessionFactory

    class SessionHost(ABC):
        @property
        @abstractmethod
        def async_session_factory(self) -> SessionFactory: ...
else:
    SessionHost = object
