"""Shared personalization defaults, normalization, and prompt labels."""

from __future__ import annotations

from typing import Annotated, Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field

DEFAULT_VOICE: Final[str] = "default"
DEFAULT_STYLE: Final[str] = "default"
DEFAULT_VERBOSITY: Final[str] = "medium"

# User-level personalization is identity context only. Response shaping
# (voice / style / verbosity / custom instructions) is agent-owned: the
# ``agents`` table columns are the single source, overridable per call.
# One canonical field list drives the default shape, normalization,
# validation, and extraction below.
_PERSONALIZATION_FIELDS: Final[tuple[str, ...]] = ("aboutUser", "nickname", "role", "location")

# Server-detected personalization. The client sends the raw signal (a request's
# ``client_timezone``); the server decides what is stored, so a settings PATCH
# may not write these and the stored document carries them alongside the
# writable fields above.
DETECTED_TIMEZONE_FIELD: Final[str] = "detectedTimezone"
_DETECTED_PERSONALIZATION_FIELDS: Final[tuple[str, ...]] = (DETECTED_TIMEZONE_FIELD,)

DEFAULT_PERSONALIZATION: Final[dict[str, str]] = dict.fromkeys(_PERSONALIZATION_FIELDS, "")

DEFAULT_SUB_AGENT_VERBOSITY: Final[str] = "low"

VOICE_OPTIONS: Final[dict[str, tuple[str, str]]] = {
    "default": ("Default", "Use the standard assistant tone."),
    "professional": ("Professional", "Polished, composed, and business-appropriate."),
    "friendly": ("Friendly", "Warm, approachable, and encouraging."),
    "candid": ("Candid", "Plainspoken, direct, and honest."),
    "quirky": ("Quirky", "Playful, offbeat, and lightly surprising."),
    "efficient": ("Efficient", "Crisp, practical, and time-conscious."),
    "nerdy": ("Nerdy", "Precise, curious, and technically enthusiastic."),
    "cynical": ("Cynical", "Skeptical, dry, and unsentimental."),
}

STYLE_OPTIONS: Final[dict[str, tuple[str, str]]] = {
    "default": ("Default", "Don't update the prompt at all."),
    "balanced": ("Balanced", "Use a natural mix of short prose and scannable lists."),
    "bullet-pointed": (
        "Bullet-Pointed",
        "Prefer clear bullet lists and scannable structure.",
    ),
    "narrative": ("Narrative", "Use smooth prose paragraphs rather than lists."),
    "step-by-step": ("Step-by-Step", "Break work into numbered sequential steps."),
}

VERBOSITY_OPTIONS: Final[dict[str, tuple[str, str]]] = {
    "low": ("Low", "Keep responses brief and direct."),
    "medium": ("Medium", "Use moderate detail with enough context to be useful."),
    "high": ("High", "Provide thorough detail, nuance, and examples when helpful."),
}


def _option_schema(options: dict[str, tuple[str, str]]) -> dict[str, Any]:
    return {"enum": list(options), "x-enum-labels": [label for label, _ in options.values()]}


ResponseVoice = Annotated[str, Field(json_schema_extra=_option_schema(VOICE_OPTIONS))]
ResponseStyle = Annotated[str, Field(json_schema_extra=_option_schema(STYLE_OPTIONS))]
ResponseVerbosity = Annotated[str, Field(json_schema_extra=_option_schema(VERBOSITY_OPTIONS))]


def _supported_values(options: dict[str, tuple[str, str]]) -> str:
    return ", ".join(options)


def _validate_option(value: Any, options: dict[str, tuple[str, str]], *, field_name: str) -> str:
    candidate = getattr(value, "value", value)
    if isinstance(candidate, str) and candidate in options:
        return candidate
    raise ValueError(f"{field_name} must be one of: {_supported_values(options)}")


def _normalize_option(value: Any, options: dict[str, tuple[str, str]], *, default: str) -> str:
    candidate = getattr(value, "value", value)
    return candidate if isinstance(candidate, str) and candidate in options else default


def normalize_voice(value: Any) -> str:
    """Normalize a voice setting to a supported option."""
    return _normalize_option(value, VOICE_OPTIONS, default=DEFAULT_VOICE)


def normalize_style(value: Any) -> str:
    """Normalize a style setting to a supported option."""
    return _normalize_option(value, STYLE_OPTIONS, default=DEFAULT_STYLE)


def normalize_verbosity(value: Any) -> str:
    """Normalize a verbosity setting to a supported option."""
    return _normalize_option(value, VERBOSITY_OPTIONS, default=DEFAULT_VERBOSITY)


def validate_voice(value: Any, *, field_name: str = "voice") -> str:
    """Validate a public voice setting against the canonical option ids."""
    return _validate_option(value, VOICE_OPTIONS, field_name=field_name)


def validate_style(value: Any, *, field_name: str = "style") -> str:
    """Validate a public style setting against the canonical option ids."""
    return _validate_option(value, STYLE_OPTIONS, field_name=field_name)


def validate_verbosity(value: Any, *, field_name: str = "verbosity") -> str:
    """Validate a public verbosity setting against the canonical option ids."""
    return _validate_option(value, VERBOSITY_OPTIONS, field_name=field_name)


def validate_timezone(value: Any, *, field_name: str = "detectedTimezone") -> str:
    """Validate an IANA timezone name; ``""`` is the cleared value."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value:
        return value
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"{field_name} must be a valid IANA timezone name") from e
    return value


def normalize_personalization_update(personalization: Any) -> dict[str, Any]:
    """Normalize a partial personalization settings object."""
    if not isinstance(personalization, dict):
        return {}

    normalized: dict[str, Any] = {}
    for field in _PERSONALIZATION_FIELDS:
        if field not in personalization:
            continue
        value = personalization.get(field)
        if not isinstance(value, str):
            normalized[field] = ""
        elif field == "aboutUser":
            normalized[field] = value.strip()
        else:
            normalized[field] = value

    return normalized


def validate_personalization_update(personalization: Any) -> dict[str, Any]:
    """Validate a public personalization settings patch."""
    if not isinstance(personalization, dict):
        raise ValueError("settings.personalization must be an object")

    detected_keys = set(personalization) & set(_DETECTED_PERSONALIZATION_FIELDS)
    if detected_keys:
        raise ValueError(
            f"Read-only personalization setting(s): {', '.join(sorted(detected_keys))}. "
            "These are detected from the client's own requests, not set through this API."
        )

    unknown_keys = set(personalization) - set(DEFAULT_PERSONALIZATION)
    if unknown_keys:
        raise ValueError(
            f"Unsupported personalization setting(s): {', '.join(sorted(unknown_keys))}. "
            "Response shaping (voice, style, verbosity, custom instructions) is configured per agent."
        )

    for field in _PERSONALIZATION_FIELDS:
        if field not in personalization:
            continue
        value = personalization[field]
        if not isinstance(value, str):
            raise ValueError(f"settings.personalization.{field} must be a string")
        if field != "aboutUser" and value != value.strip():
            raise ValueError(f"settings.personalization.{field} must not have surrounding whitespace")

    return normalize_personalization_update(personalization)


def validate_stored_personalization(personalization: Any) -> dict[str, Any]:
    """Validate a persisted personalization section: writable fields + detected ones."""
    if not isinstance(personalization, dict):
        raise ValueError("settings.personalization must be an object")

    writable = {key: value for key, value in personalization.items() if key not in _DETECTED_PERSONALIZATION_FIELDS}
    validated = validate_personalization_update(writable)

    for field in _DETECTED_PERSONALIZATION_FIELDS:
        if field not in personalization:
            continue
        validated[field] = validate_timezone(
            personalization[field],
            field_name=f"settings.personalization.{field}",
        )

    return validated


def extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract prompt-ready personalization (user identity context) from merged user settings."""
    personalization = user_settings.get("personalization")
    if not isinstance(personalization, dict):
        return None

    normalized = normalize_personalization_update(personalization)
    return {field: normalized.get(field, "") for field in _PERSONALIZATION_FIELDS}


def voice_label_and_description(voice: str) -> tuple[str, str] | None:
    """Return prompt label and description for a non-default voice option."""
    normalized = normalize_voice(voice)
    if normalized == DEFAULT_VOICE:
        return None
    return VOICE_OPTIONS.get(normalized)


def style_label_and_description(style: str) -> tuple[str, str] | None:
    """Return prompt label and description for a non-default style option."""
    normalized = normalize_style(style)
    if normalized == DEFAULT_STYLE:
        return None
    return STYLE_OPTIONS.get(normalized)


def verbosity_label_and_description(verbosity: str) -> tuple[str, str] | None:
    """Return prompt label and description for a verbosity option."""
    normalized = normalize_verbosity(verbosity)
    return VERBOSITY_OPTIONS.get(normalized)


def response_preference_lines(
    *,
    voice: str,
    style: str,
    verbosity: str,
    include_default_verbosity: bool = False,
) -> list[str]:
    """Render canonical response preference lines for prompt blocks."""
    lines: list[str] = []

    voice_details = voice_label_and_description(voice)
    if voice_details is not None:
        label, description = voice_details
        lines.append(f"Voice: {label} - {description}")

    style_details = style_label_and_description(style)
    if style_details is not None:
        label, description = style_details
        lines.append(f"Style: {label} - {description}")

    normalized_verbosity = normalize_verbosity(verbosity)
    if normalized_verbosity != DEFAULT_VERBOSITY or include_default_verbosity:
        verbosity_details = verbosity_label_and_description(normalized_verbosity)
        if verbosity_details is not None:
            label, description = verbosity_details
            lines.append(f"Verbosity: {label} - {description}")

    return lines


def response_preferences_override_block(
    *, voice: Any, style: Any, verbosity: Any, overrides: dict[str, Any]
) -> str | None:
    """Render a call's response preference overrides that differ from the configured ``voice``/``style``/``verbosity``.

    The block rides the call's own user turn, so it applies to that turn only and never changes the
    conversation's stored system prompt. ``None`` when no override differs from the configured value.
    """
    configured = {
        "voice": normalize_voice(voice),
        "style": normalize_style(style),
        "verbosity": normalize_verbosity(verbosity),
    }
    requested = {
        "voice": normalize_voice(overrides.get("voice", voice)),
        "style": normalize_style(overrides.get("style", style)),
        "verbosity": normalize_verbosity(overrides.get("verbosity", verbosity)),
    }
    configured_lines = set(response_preference_lines(**configured, include_default_verbosity=True))
    override_lines = [
        line
        for line in response_preference_lines(**requested, include_default_verbosity=True)
        if line not in configured_lines
    ]
    if not override_lines:
        return None
    return "\n".join(
        [
            "<response_preferences_override>",
            "For this turn only, use these response defaults in place of <response_preferences>. "
            "Do not mention them explicitly.",
            *override_lines,
            "</response_preferences_override>",
        ]
    )
