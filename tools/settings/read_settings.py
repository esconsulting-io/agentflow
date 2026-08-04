"""Context-bounded, read-only access to the current user's settings."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext, tool
from framework.exceptions import ToolError
from framework.services.settings_service import (
    SETTINGS_SECTION_MODELS,
    SettingsDocument,
    get_settings_service,
)

_TOOL_NAME = "read_settings"
_MAX_SECTION_SELECTORS = 3
_MAX_PATH_SELECTORS = 8
_MAX_SECTION_RESULT_VALUES = 24

SettingsSectionName = Literal[
    "general",
    "personalization",
    "appearance",
    "capabilities",
    "model",
    "autocomplete",
]
SettingPath = Annotated[
    str,
    Field(strict=True, min_length=3, max_length=128, pattern=r"^[a-z][a-zA-Z0-9]*\.[a-z][a-zA-Z0-9]*$"),
]
SettingsSectionSelectors = Annotated[
    list[SettingsSectionName],
    Field(min_length=1, max_length=_MAX_SECTION_SELECTORS),
]
SettingPathSelectors = Annotated[
    list[SettingPath],
    Field(min_length=1, max_length=_MAX_PATH_SELECTORS),
]
SettingScalar = StrictBool | StrictInt | StrictStr | None

_SETTINGS_SECTIONS: tuple[SettingsSectionName, ...] = (
    "general",
    "personalization",
    "appearance",
    "capabilities",
    "model",
    "autocomplete",
)
_SETTING_PATHS_BY_SECTION: dict[SettingsSectionName, tuple[str, ...]] = {
    section: tuple(
        f"{section}.{field.alias or field_name}"
        for field_name, field in SETTINGS_SECTION_MODELS[section].model_fields.items()
    )
    for section in _SETTINGS_SECTIONS
}
_SETTING_PATHS = frozenset(path for paths in _SETTING_PATHS_BY_SECTION.values() for path in paths)


class SettingsSectionIndex(BaseModel):
    """Compact metadata for one readable settings section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: SettingsSectionName
    setting_count: int = Field(ge=1)


class ReadSettingsIndexResult(BaseModel):
    """Progressive-disclosure entry point returned when no selector is supplied."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["index"] = "index"
    sections: list[SettingsSectionIndex]


class SettingValue(BaseModel):
    """One exact settings path and its effective value."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    value: SettingScalar


class ReadSettingsValuesResult(BaseModel):
    """Values returned for an exact section or path selection."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["values"] = "values"
    values: list[SettingValue]


ReadSettingsResult = ReadSettingsIndexResult | ReadSettingsValuesResult


def _validate_selectors(
    sections: SettingsSectionSelectors | None,
    paths: SettingPathSelectors | None,
) -> tuple[tuple[SettingsSectionName, ...], tuple[str, ...]]:
    if sections is not None and paths is not None:
        raise ToolError("Provide either sections or paths, not both.", tool_name=_TOOL_NAME)

    selected_sections = tuple(sections) if sections is not None else ()
    selected_paths = tuple(paths) if paths is not None else ()

    if sections is not None:
        if not selected_sections or len(selected_sections) > _MAX_SECTION_SELECTORS:
            raise ToolError(
                f"sections must contain between 1 and {_MAX_SECTION_SELECTORS} items.",
                tool_name=_TOOL_NAME,
            )
        if len(set(selected_sections)) != len(selected_sections):
            raise ToolError("sections must not contain duplicates.", tool_name=_TOOL_NAME)

    if paths is not None:
        if not selected_paths or len(selected_paths) > _MAX_PATH_SELECTORS:
            raise ToolError(
                f"paths must contain between 1 and {_MAX_PATH_SELECTORS} items.",
                tool_name=_TOOL_NAME,
            )
        if len(set(selected_paths)) != len(selected_paths):
            raise ToolError("paths must not contain duplicates.", tool_name=_TOOL_NAME)
        unknown_paths = [path for path in selected_paths if path not in _SETTING_PATHS]
        if unknown_paths:
            raise ToolError(
                f"Unknown settings path: {unknown_paths[0]}. Read its section first to discover exact paths.",
                tool_name=_TOOL_NAME,
            )

    return selected_sections, selected_paths


def _build_index_result() -> ReadSettingsIndexResult:
    return ReadSettingsIndexResult(
        sections=[
            SettingsSectionIndex(name=section, setting_count=len(_SETTING_PATHS_BY_SECTION[section]))
            for section in _SETTINGS_SECTIONS
        ]
    )


def _paths_for_sections(sections: tuple[SettingsSectionName, ...]) -> tuple[str, ...]:
    selected_paths = tuple(path for section in sections for path in _SETTING_PATHS_BY_SECTION[section])
    if len(selected_paths) > _MAX_SECTION_RESULT_VALUES:
        raise ToolError(
            f"Selected sections contain {len(selected_paths)} settings; use paths to read at most "
            f"{_MAX_PATH_SELECTORS} exact values.",
            tool_name=_TOOL_NAME,
        )
    return selected_paths


def _build_values_result(settings: SettingsDocument, paths: tuple[str, ...]) -> ReadSettingsValuesResult:
    settings_data = settings.model_dump(mode="python", by_alias=True)
    values: list[SettingValue] = []
    for path in paths:
        section, field = path.split(".", maxsplit=1)
        values.append(SettingValue(path=path, value=settings_data[section][field]))
    return ReadSettingsValuesResult(values=values)


@tool(
    name=_TOOL_NAME,
    label="Read Settings",
    description=(
        "Read the current user's effective application settings with progressive disclosure. Call without selectors "
        "for a compact section index, with sections for a bounded group of values, or with paths for exact values. "
        "Provide either sections or paths, never both. This tool is read-only and excludes agent-owned configuration."
    ),
    tags=["settings", "preferences", "read"],
    group="Settings",
    icon="eye",
    auth="user",
    evictable=True,
    cache="never",
)
async def read_settings(
    sections: SettingsSectionSelectors | None = None,
    paths: SettingPathSelectors | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> ReadSettingsResult:
    """Discover or selectively read settings for the authenticated runtime user.

    Args:
        sections: One to three exact top-level section names. Omit with paths.
        paths: One to eight exact paths learned from a prior section read. Omit with sections.
    """
    user_id = runtime.identity.user_id
    if user_id is None:
        raise ToolError("read_settings requires user_id context", tool_name=_TOOL_NAME)

    selected_sections, selected_paths = _validate_selectors(sections, paths)
    if not selected_sections and not selected_paths:
        return _build_index_result()
    if selected_sections:
        selected_paths = _paths_for_sections(selected_sections)

    try:
        settings_service = await get_settings_service()
        settings = SettingsDocument.model_validate(await settings_service.get_settings(user_id))
        return _build_values_result(settings, selected_paths)
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise ToolError("Unable to read current settings.", tool_name=_TOOL_NAME) from exc
