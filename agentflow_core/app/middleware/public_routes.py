"""Toggle for serving the public API docs (Swagger/ReDoc/OpenAPI).

Authentication is enforced per-endpoint via ``Depends(get_current_user)``;
there is no path-based allowlist. This module only decides whether
``app/asgi.py`` mounts the docs routes at all.
"""

from functools import cache

from agentflow_core.config.settings import settings

_DOCS_PUBLIC_ENVIRONMENTS = {"dev", "development", "test", "testing", "local"}


@cache
def public_docs_enabled() -> bool:
    """Resolve the public-docs toggle once; the env is fixed post-boot.

    Tests that flip the env can call ``public_docs_enabled.cache_clear()``.
    """
    if settings.AGENTFLOW_ENABLE_PUBLIC_DOCS is not None:
        return settings.AGENTFLOW_ENABLE_PUBLIC_DOCS
    return settings.ENVIRONMENT.strip().lower() in _DOCS_PUBLIC_ENVIRONMENTS
