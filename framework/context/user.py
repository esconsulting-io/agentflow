"""
User context loading for prompt variable resolution.

This module provides user information for use in agent prompts,
pulled from Salesforce user data.
"""

from functools import lru_cache

from framework.context.models import UserContext
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@lru_cache(maxsize=128)
def _get_cached_default() -> UserContext:
    """
    Get default user context (cached).

    Used as fallback when async loading fails or for initial loads.
    """
    return UserContext(
        name="John Doe",
        role="Sales Manager",
        email="john@syncly.com",
        title="Sales Manager",
        department="Sales",
    )


async def load_user_context(user_id: str | None = None) -> UserContext:
    """
    Load user context from Salesforce tools.

    Uses the user information fetched by get_current_user_business_summary_from_mappings()
    to populate real user data.

    Args:
        user_id: User ID for fetching user-specific data (currently unused,
                 tools determine user from auth context)

    Returns:
        UserContext with real data, or defaults if loading fails

    Note:
        This function calls async tools that require Salesforce authentication.
        If tools fail (no auth, network issues), returns default values.
    """
    try:
        # Import here to avoid circular dependencies
        from tools.salesforce.context_tools import (
            get_current_user_business_summary_from_mappings,
            get_salesforce_field_mappings,
        )

        # Get mappings first (required by summary function)
        mappings_result = await get_salesforce_field_mappings()
        mappings = mappings_result.get("mappings", {}) if isinstance(mappings_result, dict) else {}

        # Get user summary which includes user info
        summary = await get_current_user_business_summary_from_mappings(mappings)

        # Extract user info
        user_info = summary.get("user", {})

        if not user_info:
            logger.debug("No user info in summary, using defaults")
            return _get_cached_default()

        # Map to UserContext
        name = user_info.get("name", "Unknown User")
        
        # Determine role from title or default
        title = user_info.get("title")
        role = title if title else "User"
        
        # If title contains manager/director/vp, use that as role
        if title:
            title_lower = title.lower()
            if "manager" in title_lower:
                role = "Manager"
            elif "director" in title_lower:
                role = "Director"
            elif "vp" in title_lower or "vice president" in title_lower:
                role = "VP"
            elif "sales" in title_lower:
                role = "Sales"
            else:
                role = title

        return UserContext(
            name=name,
            role=role,
            email=user_info.get("email", ""),
            title=title,
            department=user_info.get("department"),
        )

    except Exception as e:
        logger.debug(f"Failed to load user context, using defaults: {e}")
        return _get_cached_default()


def get_user_context_sync(user_id: str | None = None) -> UserContext:
    """
    Get user context synchronously (returns cached defaults).

    This is used for module-level f-strings that can't await async functions.
    For real-time data, agents should call load_user_context() async
    during initialization.

    Args:
        user_id: User ID (unused in sync version)

    Returns:
        UserContext with default values
    """
    return _get_cached_default()

