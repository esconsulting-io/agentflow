"""Base classes for SDK resources."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow._transport import AsyncTransport


class AsyncResource:
    """Common base for every async resource namespace.

    The class flag `_agentflow_resource` is used by `_SyncProxy` to detect that
    an attribute is a sub-resource that should also be wrapped.
    """

    _agentflow_resource = True

    def __init__(self, transport: AsyncTransport) -> None:
        self._transport = transport
