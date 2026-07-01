"""Shared guardrail type definitions."""

from __future__ import annotations

from typing_extensions import TypedDict


class GuardrailRuntimeSettings(TypedDict):
    policy: str
    replacement_message: str
    model: str
