"""Errors raised by sandbox tool discovery."""

from __future__ import annotations


class SandboxDiscoverError(ValueError):
    """Raised when tool discovery rejects the module source.

    ``failure_code`` is ``import_policy`` when the module inspects cleanly but does not bundle, which means an import
    outside the ``@agentflow/sandbox`` SDK and the module's own relative files; otherwise ``invalid_source``.
    """

    def __init__(self, message: str, *, failure_code: str = "invalid_source") -> None:
        super().__init__(message)
        self.failure_code = failure_code


class SandboxValidationUnavailable(SandboxDiscoverError):
    """The structural validator could not run; the draft may be retried."""


__all__ = ["SandboxDiscoverError", "SandboxValidationUnavailable"]
