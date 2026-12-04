"""
Icon Resolution Utilities

Resolves an icon key to the icon fields returned in API responses.
"""

_DEFAULT_ICON = "beaker"


def get_icon_metadata(icon: str | None) -> dict[str, str | None]:
    """
    Get icon metadata for API responses.

    Args:
        icon: Exact built-in key (e.g., "envelope") or tenant asset UUID

    Returns:
        dict with:
            - icon: The selection, or "beaker" when ``icon`` is empty
            - url: Always None; selections are keys or UUIDs
            - display: Same value as ``icon``
    """
    resolved = icon or _DEFAULT_ICON
    return {"icon": resolved, "url": None, "display": resolved}
