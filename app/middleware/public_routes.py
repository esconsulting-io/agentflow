"""
Public Routes Registry

Centralized registry of routes that don't require authentication.
These routes are explicitly designated as public for:
- Health checks and monitoring
- API documentation
- Base application defaults
- System status endpoints
"""

from functools import cache
import os

PUBLIC_DOCS_ENV = "AGENTFLOW_ENABLE_PUBLIC_DOCS"
_TRUE_VALUES = {"1", "true", "yes", "on"}
_DOCS_PUBLIC_ENVIRONMENTS = {"dev", "development", "test", "testing", "local"}

# Public routes that don't require authentication
PUBLIC_ROUTES = (
    "/",  # Root health check
    "/health",  # Load balancer health checks
    "/api/v1/settings/defaults",  # Base application defaults (no user data)
    "/api/v1/knowledge-bases/search-defaults",  # KB search defaults (no user data)
)

PUBLIC_DOC_ROUTES = (
    "/docs",  # Swagger documentation
    "/redoc",  # ReDoc documentation
    "/openapi.json",  # OpenAPI schema
)

# Public route prefixes that don't require authentication
PUBLIC_ROUTE_PREFIXES = (
    "/docs",  # Documentation assets
    "/redoc",  # ReDoc assets
)


@cache
def public_docs_enabled() -> bool:
    """Resolve the public-docs toggle once. The env is fixed post-boot, so
    this runs per request otherwise (``is_public_route`` calls it up to 3×).
    Tests that flip the env can call ``public_docs_enabled.cache_clear()``.
    """
    explicit = os.getenv(PUBLIC_DOCS_ENV)
    if explicit is not None:
        return explicit.strip().lower() in _TRUE_VALUES
    return os.getenv("ENVIRONMENT", "dev").strip().lower() in _DOCS_PUBLIC_ENVIRONMENTS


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

    if public_docs_enabled() and path in PUBLIC_DOC_ROUTES:
        return True

    # Check prefix matches
    return public_docs_enabled() and any(path.startswith(prefix) for prefix in PUBLIC_ROUTE_PREFIXES)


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
