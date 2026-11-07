"""Canonical user-settings builders for tests."""

from typing import Any

from framework.services.settings_service import SettingsDocument, StoredSettings


def user_settings_fixture(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the complete wire-format settings document returned by the service."""
    settings = StoredSettings.model_validate(overrides or {}).model_dump(mode="python", by_alias=True)
    return SettingsDocument.model_validate(settings).model_dump(mode="python", by_alias=True)
