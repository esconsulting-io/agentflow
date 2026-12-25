"""Shared integration availability result."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class IntegrationAvailability:
    integration_id: str
    configured: bool
    source: str
    status: str
    reason: str | None = None
