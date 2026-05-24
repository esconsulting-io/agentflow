"""
Icon URL Resolution Utilities

Provides utilities for resolving icon identifiers to URLs based on icon type.
Supports Heroicons, custom SVGs, provider logos, emojis, and external URLs.
"""

from framework.models.enums import IconType

# Per-type rules: (strip_svg_suffix, url_equals_icon).
# Unknown / missing types resolve through HEROICON's rule (the default).
_RULES: dict[str, tuple[bool, bool]] = {
    IconType.CUSTOM.value: (True, False),
    IconType.PROVIDER.value: (True, False),
    IconType.EMOJI.value: (False, False),
    IconType.URL.value: (False, True),
    IconType.HEROICON.value: (False, False),
}


def resolve_icon(icon: str | None, icon_type: str | None = None, variant: str | None = None) -> dict[str, str | None]:
    """
    Resolve icon identifier to URL or representation.

    Args:
        icon: Icon identifier (e.g., "salesforce", "envelope", "📚")
        icon_type: Icon type (heroicon, custom, provider, emoji, url)
        variant: Icon variant (e.g., "white", "black" for providers)

    Returns:
        dict with:
            - type: Icon type (heroicon, custom, provider, emoji, url)
            - icon: Original icon identifier
            - url: URL to icon resource (None for heroicons and emojis)
            - display: Display value (icon identifier for heroicons, emoji char for emoji)
    """
    if not icon:
        return {"type": IconType.HEROICON.value, "icon": "beaker", "url": None, "display": "beaker"}
    resolved_type = icon_type if icon_type in _RULES else IconType.HEROICON.value
    strip_svg, url_eq_icon = _RULES[resolved_type]
    display = icon.replace(".svg", "") if strip_svg else icon
    payload: dict[str, str | None] = {
        "type": resolved_type,
        "icon": display,
        "url": display if url_eq_icon else None,
        "display": display,
    }
    if resolved_type == IconType.PROVIDER.value:
        payload["variant"] = variant or "white"
    return payload


def get_icon_metadata(
    icon: str | None,
    icon_type: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    animation_type: str | None = None,
) -> dict:
    """
    Get complete icon metadata for API responses.

    Args:
        icon: Icon identifier
        icon_type: Icon type
        icon_color: Icon color hint
        icon_variant: Icon variant (outline, solid, or provider variant)
        animation_type: Animation type

    Returns:
        Complete icon metadata dict ready for API response
    """
    resolved = resolve_icon(icon, icon_type, icon_variant)
    return {**resolved, "color": icon_color, "variant": icon_variant, "animation": animation_type}
