"""Shared personalization defaults, normalization, and prompt labels."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

LEGACY_VOICE_KEY: Final[str] = "baseStyleTone"
DEFAULT_PERSONALIZATION: Final[dict[str, str]] = {
    "voice": "default",
    "style": "default",
    "customInstructions": "",
    "aboutUser": "",
}

VOICE_OPTIONS: Final[dict[str, str]] = {
    "default": "Default",
    "professional": "Professional",
    "friendly": "Friendly",
    "candid": "Candid",
    "quirky": "Quirky",
    "efficient": "Efficient",
    "nerdy": "Nerdy",
    "cynical": "Cynical",
}

STYLE_OPTIONS: Final[dict[str, tuple[str, str]]] = {
    "default": ("Default", "Don't update the prompt at all."),
    "concise": ("Concise", "Short, direct, minimal words. Gets straight to the point with no fluff."),
    "detailed": ("Detailed", "Thorough, comprehensive explanations with examples, context, and nuance."),
    "bullet-pointed": (
        "Bullet-Pointed",
        "Primarily uses clear bullet lists, sub-bullets, and scannable structure.",
    ),
    "narrative": ("Narrative", "Written in smooth, flowing prose paragraphs (story-like or essay style)."),
    "step-by-step": ("Step-by-Step", "Breaks everything into numbered, sequential instructions or stages."),
    "balanced": ("Balanced", "Smart mix of short prose + bullets/lists for both clarity and depth."),
}

_MISSING: Final[object] = object()


def normalize_voice(value: Any) -> str:
    """Normalize a voice setting to a supported option."""
    if not isinstance(value, str):
        return DEFAULT_PERSONALIZATION["voice"]
    normalized = value.strip().lower()
    return normalized if normalized in VOICE_OPTIONS else DEFAULT_PERSONALIZATION["voice"]


def normalize_style(value: Any) -> str:
    """Normalize a style setting to a supported option."""
    if not isinstance(value, str):
        return DEFAULT_PERSONALIZATION["style"]
    normalized = value.strip().lower().replace("_", "-")
    return normalized if normalized in STYLE_OPTIONS else DEFAULT_PERSONALIZATION["style"]


def normalize_personalization_update(personalization: Any) -> dict[str, Any]:
    """Normalize a partial personalization settings object.

    The public setting was renamed from ``baseStyleTone`` to ``voice``. We
    still accept the legacy key from stored settings or older clients, but do
    not return it from normalized settings.
    """
    if not isinstance(personalization, dict):
        return {}

    normalized = {key: value for key, value in personalization.items() if key != LEGACY_VOICE_KEY}

    raw_legacy = personalization.get(LEGACY_VOICE_KEY, _MISSING)
    raw_voice = personalization.get("voice", _MISSING)
    if raw_voice is not _MISSING:
        normalized["voice"] = normalize_voice(raw_voice)
    elif raw_legacy is not _MISSING:
        legacy_voice = normalize_voice(raw_legacy)
        legacy_style = normalize_style(raw_legacy)
        if legacy_voice != DEFAULT_PERSONALIZATION["voice"] or legacy_style == DEFAULT_PERSONALIZATION["style"]:
            normalized["voice"] = legacy_voice

    if raw_legacy is not _MISSING and "style" not in personalization:
        legacy_style = normalize_style(raw_legacy)
        if legacy_style != DEFAULT_PERSONALIZATION["style"]:
            normalized["style"] = legacy_style

    raw_style = personalization.get("style", _MISSING)
    if raw_style is not _MISSING:
        normalized["style"] = normalize_style(raw_style)

    if "customInstructions" in personalization:
        value = personalization.get("customInstructions")
        normalized["customInstructions"] = value.strip() if isinstance(value, str) else ""
    if "aboutUser" in personalization:
        value = personalization.get("aboutUser")
        normalized["aboutUser"] = value.strip() if isinstance(value, str) else ""

    return normalized


def personalization_cache_scope_key(personalization: Any) -> str | None:
    """Return a stable cache suffix for prompt-relevant personalization data."""
    if not isinstance(personalization, dict):
        return None

    normalized = normalize_personalization_update(personalization)
    prompt_relevant = {
        "voice": normalize_voice(normalized.get("voice", DEFAULT_PERSONALIZATION["voice"])),
        "style": normalize_style(normalized.get("style", DEFAULT_PERSONALIZATION["style"])),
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
        "customInstructions": custom_instructions if isinstance(custom_instructions, str) else "",
        "aboutUser": about_user if isinstance(about_user, str) else "",
    }


def voice_label(voice: str) -> str:
    """Return the display label for a normalized voice option."""
    return VOICE_OPTIONS.get(normalize_voice(voice), VOICE_OPTIONS[DEFAULT_PERSONALIZATION["voice"]])


def style_label_and_description(style: str) -> tuple[str, str] | None:
    """Return prompt label and description for a non-default style option."""
    normalized = normalize_style(style)
    if normalized == DEFAULT_PERSONALIZATION["style"]:
        return None
    return STYLE_OPTIONS.get(normalized)
