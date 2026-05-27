"""Shared personalization defaults, normalization, and prompt labels."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

DEFAULT_PERSONALIZATION: Final[dict[str, str]] = {
    "voice": "default",
    "style": "default",
    "verbosity": "medium",
    "customInstructions": "",
    "aboutUser": "",
}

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
    return _normalize_option(value, VOICE_OPTIONS, default=DEFAULT_PERSONALIZATION["voice"])


def normalize_style(value: Any) -> str:
    """Normalize a style setting to a supported option."""
    return _normalize_option(value, STYLE_OPTIONS, default=DEFAULT_PERSONALIZATION["style"])


def normalize_verbosity(value: Any) -> str:
    """Normalize a verbosity setting to a supported option."""
    return _normalize_option(value, VERBOSITY_OPTIONS, default=DEFAULT_PERSONALIZATION["verbosity"])


def validate_voice(value: Any, *, field_name: str = "voice") -> str:
    """Validate a public voice setting against the canonical option ids."""
    return _validate_option(value, VOICE_OPTIONS, field_name=field_name)


def validate_style(value: Any, *, field_name: str = "style") -> str:
    """Validate a public style setting against the canonical option ids."""
    return _validate_option(value, STYLE_OPTIONS, field_name=field_name)


def validate_verbosity(value: Any, *, field_name: str = "verbosity") -> str:
    """Validate a public verbosity setting against the canonical option ids."""
    return _validate_option(value, VERBOSITY_OPTIONS, field_name=field_name)


def normalize_personalization_update(personalization: Any) -> dict[str, Any]:
    """Normalize a partial personalization settings object."""
    if not isinstance(personalization, dict):
        return {}

    normalized = {key: value for key, value in personalization.items() if key in DEFAULT_PERSONALIZATION}
    if "voice" in personalization:
        normalized["voice"] = normalize_voice(personalization.get("voice"))
    if "style" in personalization:
        normalized["style"] = normalize_style(personalization.get("style"))
    if "verbosity" in personalization:
        normalized["verbosity"] = normalize_verbosity(personalization.get("verbosity"))

    if "customInstructions" in personalization:
        value = personalization.get("customInstructions")
        normalized["customInstructions"] = value.strip() if isinstance(value, str) else ""
    if "aboutUser" in personalization:
        value = personalization.get("aboutUser")
        normalized["aboutUser"] = value.strip() if isinstance(value, str) else ""

    return normalized


def validate_personalization_update(personalization: Any) -> dict[str, Any]:
    """Validate a public personalization settings patch."""
    if not isinstance(personalization, dict):
        raise ValueError("settings.personalization must be an object")

    unknown_keys = set(personalization) - set(DEFAULT_PERSONALIZATION)
    if unknown_keys:
        raise ValueError(f"Unsupported personalization setting(s): {', '.join(sorted(unknown_keys))}")

    validated = dict(personalization)
    if "voice" in validated:
        validated["voice"] = validate_voice(validated["voice"], field_name="settings.personalization.voice")
    if "style" in validated:
        validated["style"] = validate_style(validated["style"], field_name="settings.personalization.style")
    if "verbosity" in validated:
        validated["verbosity"] = validate_verbosity(
            validated["verbosity"],
            field_name="settings.personalization.verbosity",
        )
    for field_name in ("customInstructions", "aboutUser"):
        if field_name in validated and not isinstance(validated[field_name], str):
            raise ValueError(f"settings.personalization.{field_name} must be a string")

    return normalize_personalization_update(validated)


def personalization_cache_scope_key(personalization: Any) -> str | None:
    """Return a stable cache suffix for prompt-relevant personalization data."""
    if not isinstance(personalization, dict):
        return None

    normalized = normalize_personalization_update(personalization)
    prompt_relevant = {
        "voice": normalize_voice(normalized.get("voice", DEFAULT_PERSONALIZATION["voice"])),
        "style": normalize_style(normalized.get("style", DEFAULT_PERSONALIZATION["style"])),
        "verbosity": normalize_verbosity(normalized.get("verbosity", DEFAULT_PERSONALIZATION["verbosity"])),
        "customInstructions": normalized.get("customInstructions") or "",
        "aboutUser": normalized.get("aboutUser") or "",
    }
    serialized = json.dumps(prompt_relevant, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract prompt-ready personalization from merged user settings."""
    personalization = user_settings.get("personalization")
    if not isinstance(personalization, dict):
        return None

    normalized = normalize_personalization_update(personalization)
    custom_instructions = normalized.get("customInstructions")
    about_user = normalized.get("aboutUser")
    return {
        "voice": normalize_voice(normalized.get("voice", DEFAULT_PERSONALIZATION["voice"])),
        "style": normalize_style(normalized.get("style", DEFAULT_PERSONALIZATION["style"])),
        "verbosity": normalize_verbosity(normalized.get("verbosity", DEFAULT_PERSONALIZATION["verbosity"])),
        "customInstructions": custom_instructions if isinstance(custom_instructions, str) else "",
        "aboutUser": about_user if isinstance(about_user, str) else "",
    }


def voice_label_and_description(voice: str) -> tuple[str, str] | None:
    """Return prompt label and description for a non-default voice option."""
    normalized = normalize_voice(voice)
    if normalized == DEFAULT_PERSONALIZATION["voice"]:
        return None
    return VOICE_OPTIONS.get(normalized)


def style_label_and_description(style: str) -> tuple[str, str] | None:
    """Return prompt label and description for a non-default style option."""
    normalized = normalize_style(style)
    if normalized == DEFAULT_PERSONALIZATION["style"]:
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
    if normalized_verbosity != DEFAULT_PERSONALIZATION["verbosity"] or include_default_verbosity:
        verbosity_details = verbosity_label_and_description(normalized_verbosity)
        if verbosity_details is not None:
            label, description = verbosity_details
            lines.append(f"Verbosity: {label} - {description}")

    return lines
