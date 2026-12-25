"""Backward-compatible JSON projections for exact decimal response values."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, PlainSerializer, model_validator

from agentflow_core.utils.decimal_format import canonical_decimal

LegacyDecimal = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]
ExactDecimal = Annotated[Decimal, PlainSerializer(canonical_decimal, return_type=str, when_used="json")]


class DecimalCompatibilityResponse(BaseModel):
    """Populate ``*_exact`` fields from their legacy numeric companions.

    Models keep both values as ``Decimal`` internally. JSON serialization alone
    projects the legacy field to a number while preserving the companion as a
    canonical decimal string.
    """

    @model_validator(mode="before")
    @classmethod
    def populate_exact_companions(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        for field_name in cls.model_fields:
            if not field_name.endswith("_exact") or field_name in data:
                continue
            legacy_name = field_name.removesuffix("_exact")
            if legacy_name in data:
                data[field_name] = data[legacy_name]
        return data
