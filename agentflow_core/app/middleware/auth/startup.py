"""Application-startup checks and warnings for the caller-authentication configuration.

``config.settings`` already failed startup on invalid or conflicting settings. This adds the checks that need the
tenant-name rules (the default tenant) or key parsing (the static-key issuer) and logs what operators must migrate: one
``auth.config.deprecated`` warning listing every deprecated name in use, and one ``auth.config.issuer_overlap`` warning
per issuer a deprecated trust list shares with another verifier.
"""

from __future__ import annotations

from agentflow_core.app.middleware.auth.static_keys import validate_static_keys
from agentflow_core.config.auth_settings import deprecated_auth_settings_in_use
from agentflow_core.config.settings import AUTH_CLAIM_NAMES, AUTH_ISSUER_OVERLAP_WARNINGS, settings
from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def _validate_default_tenant() -> None:
    default_tenant = settings.AGENTFLOW_AUTH_DEFAULT_TENANT
    if default_tenant is None:
        return
    try:
        canonical = validate_tenant_name(default_tenant)
    except ValueError as exc:
        raise RuntimeError(f"AGENTFLOW_AUTH_DEFAULT_TENANT is not a valid tenant name: {exc}") from None
    if canonical != default_tenant:
        raise RuntimeError(
            "AGENTFLOW_AUTH_DEFAULT_TENANT must be the canonical tenant name: lowercase, without surrounding whitespace"
        )


def report_auth_configuration() -> None:
    """Fail on an invalid default tenant or static key; warn about deprecated settings and deprecated-list overlaps."""
    _validate_default_tenant()
    validate_static_keys(settings)
    deprecated = deprecated_auth_settings_in_use(settings, AUTH_CLAIM_NAMES)
    if deprecated:
        listed = "; ".join(f"{name} -> {replacement or 'no replacement'}" for name, replacement in deprecated)
        logger.warning(
            f"Deprecated authentication settings are in use and will be removed: {listed}. See docs/authentication.md.",
            event="auth.config.deprecated",
            data={"settings": [{"name": name, "replacement": replacement} for name, replacement in deprecated]},
        )
    for overlap in AUTH_ISSUER_OVERLAP_WARNINGS:
        logger.warning(
            f"{overlap.setting} and {overlap.other_setting} both name issuer {overlap.issuer}; each issuer should "
            "belong to one verifier, and AGENTFLOW_AUTH_* trust lists refuse this",
            event="auth.config.issuer_overlap",
            data={"setting": overlap.setting, "other_setting": overlap.other_setting, "issuer": overlap.issuer},
        )
