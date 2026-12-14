"""Reader results with executor-owned citation evidence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class CitationSourceResult(dict[str, Any]):
    """Natural JSON object with private, executor-owned provenance, never a wire key."""

    def __init__(self, value: Mapping[str, Any], source_hint: dict[str, Any]) -> None:
        super().__init__(value)
        self.source_hint = source_hint


class CitationSourceText(str):
    """A reader's natural text page with private admission evidence."""

    source_hint: dict[str, Any]

    def __new__(cls, value: str, source_hint: dict[str, Any]):
        instance = super().__new__(cls, value)
        instance.source_hint = source_hint
        return instance
