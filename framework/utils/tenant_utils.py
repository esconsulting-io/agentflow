"""
Utilities for tenant and user context.

"""

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Default tenant name for development/testing
DEFAULT_TENANT_NAME = "default"


def get_default_tenant_name() -> str:
    """
    Get the default tenant name.
    
    Returns:
        Default tenant name (= default database name)
    """
    return DEFAULT_TENANT_NAME


def get_tenant_and_user_from_auth(
    current_user
) -> tuple[str, str | None]:
    """
    Extract tenant_name and user_id from Auth0User.
    
    Args:
        current_user: Auth0User object from middleware or None
        
    Returns:
        (tenant_name, user_id) tuple
    """
    if current_user:
        return (current_user.tenant_name, current_user.auth0_user_id)
    else:
        # Fallback to default tenant (for development mode)
        return (DEFAULT_TENANT_NAME, None)
