"""Stored settings add detected fields to the writable settings schema."""

from typing import Any

from pydantic import Field, model_validator

from agentflow_core.models.settings_patch import PersonalizationSettingsPatch, SettingsPatch
from agentflow_core.personalization import (
    DETECTED_TIMEZONE_FIELD,
    validate_stored_personalization,
)


class StoredPersonalizationSettings(PersonalizationSettingsPatch):
    """The persisted personalization section: writable fields plus detected ones.

    ``detectedTimezone`` is recorded from the client timezone a request carries,
    so it is readable but not writable through the settings PATCH.
    """

    detected_timezone: str = Field(default="", alias=DETECTED_TIMEZONE_FIELD)

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_stored_personalization(value)


class StoredSettings(SettingsPatch):
    """The persisted settings document: everything a PATCH may set, plus the
    server-detected fields only the server writes."""

    personalization: StoredPersonalizationSettings = Field(default_factory=StoredPersonalizationSettings)
