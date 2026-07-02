"""Tenant-level availability policy for conversation goals."""

from __future__ import annotations

from config.settings import GOAL_FEATURE_TENANT_ALLOWLIST


class GoalFeatureDisabledError(PermissionError):
    """Raised when goals are not enabled for the current tenant."""


def is_goal_feature_enabled(tenant_name: str | None) -> bool:
    return isinstance(tenant_name, str) and tenant_name in GOAL_FEATURE_TENANT_ALLOWLIST


def require_goal_feature_enabled(tenant_name: str | None) -> None:
    if not is_goal_feature_enabled(tenant_name):
        raise GoalFeatureDisabledError("Goals are not enabled for this tenant.")


__all__ = ["GoalFeatureDisabledError", "is_goal_feature_enabled", "require_goal_feature_enabled"]
