"""
Public Routes Registry

Centralized registry of routes that don't require authentication.
These routes are explicitly designated as public for:
- Health checks and monitoring
- API documentation
- Base application defaults
- System status endpoints
"""

# Public routes that don't require authentication
PUBLIC_ROUTES = [
    "/",                      # Root health check
    "/health",               # Load balancer health checks  
    "/docs",                 # Swagger documentation
    "/redoc",                # ReDoc documentation
    "/openapi.json",         # OpenAPI schema
    "/settings/defaults",    # Base application defaults (no user data)
]

# Public route prefixes that don't require authentication
PUBLIC_ROUTE_PREFIXES = [
    "/docs",      # Documentation assets
    "/redoc",     # ReDoc assets
    "/assets",    # Static assets (icons, etc.)
]


def is_public_route(path: str) -> bool:
    """
    Check if a route should be public (no authentication required).
    
    Args:
        path: The request path to check
        
    Returns:
        True if the route is public, False if authentication is required
    """
    # Check exact matches
    if path in PUBLIC_ROUTES:
        return True
    
    # Check prefix matches
    for prefix in PUBLIC_ROUTE_PREFIXES:
        if path.startswith(prefix):
            return True
    
    return False


def is_protected_route(path: str) -> bool:
    """
    Check if a route should be protected (requires authentication).
    
    This is the inverse of is_public_route() for clarity.
    
    Args:
        path: The request path to check
        
    Returns:
        True if authentication is required, False if the route is public
    """
    return not is_public_route(path)

