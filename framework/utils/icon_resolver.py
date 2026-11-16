"""
Icon Resolution Utilities

Resolves an icon key to the icon fields returned in API responses.
"""

_DEFAULT_ICON = "beaker"


def get_icon_metadata(icon: str | None) -> dict[str, str | None]:
    """
    Get icon metadata for API responses.

    Args:
        icon: Icon key (e.g., "envelope")

    Returns:
        dict with:
            - icon: The icon key, or "beaker" when ``icon`` is empty
            - url: Always None; icons are keys, not URLs
            - display: Same value as ``icon``
    """
    resolved = icon or _DEFAULT_ICON
    return {"icon": resolved, "url": None, "display": resolved}
