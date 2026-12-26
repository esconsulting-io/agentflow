"""Register public extension contributions with the active installation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal

from fastapi import APIRouter

from agentflow_core.base_client import BaseClientSingleton
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.installation.contributions import (
    ExtensionApiRouterContribution as ExtensionApiRouterContribution,
    ExtensionApiRouterMount,
    ExtensionContributionRegistry as ExtensionContributionRegistry,
    ExtensionReadinessCheck,
    ExtensionReadinessError as ExtensionReadinessError,
    ExtensionScheduledJobContribution as ExtensionScheduledJobContribution,
    ExtensionScheduledJobHandler,
    ExtensionShutdownHook,
    extension_contribution_registry,
)
from agentflow_core.llm.model_pricing import ExtensionModelPricingSource
from agentflow_core.llm.model_registry import ModelSpec
from agentflow_core.plugins.contributed_resources import (
    CatalogExposurePolicyContribution as CatalogExposurePolicyContribution,
)


def register_resource_policy(
    resource_type: Literal["skill", "artifact_type"],
    resource_name: str,
    *,
    default_agents: Iterable[str],
    excluded_agents: Iterable[str] = (),
    admin_only: bool = False,
    default_for_new_agent: bool = False,
) -> None:
    """Replace resource defaults and optionally restrict access for an installation.

    Exclusions deactivate existing system-agent assignments during convergence;
    they never delete resource definitions or change user-created agents.
    """
    extension_contribution_registry.register_resource_policy(
        resource_type,
        resource_name,
        default_agents=default_agents,
        excluded_agents=excluded_agents,
        admin_only=admin_only,
        default_for_new_agent=default_for_new_agent,
    )


def register_agent_tool_defaults(agent_name: str, tool_names: Iterable[str]) -> None:
    """Add default tool assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_tool_defaults(agent_name, tool_names)


def register_agent_team_wiki(
    agent_name: str,
    *,
    service_write_prefixes: Iterable[str] = (),
    index_path: str = "index.md",
) -> None:
    """Let an agent use the tenant's shared team wiki.

    The agent's wiki tools then accept ``scope="team"``, and its prompt lists up to 50 entries of the team page at
    ``index_path``; that ``available_team_wiki`` block joins the agent's default prompt composition when it is
    installed. When the tenant service principal runs the agent (not a person, and not a run delegated by one),
    it may write only under ``service_write_prefixes`` (directories ending in ``/``) and may never delete.
    """
    extension_contribution_registry.register_agent_team_wiki(
        agent_name, service_write_prefixes=service_write_prefixes, index_path=index_path
    )


def register_tool_runtime_policy(policy_id: str, *, disabled_tools: Iterable[str]) -> None:
    """Disable exact tool names throughout this installation, including existing assignments."""
    extension_contribution_registry.register_tool_runtime_policy(policy_id, disabled_tools=disabled_tools)


def register_catalog_exposure_policy(
    policy_id: str,
    *,
    hidden_tools: Iterable[str] = (),
    hidden_artifacts: Iterable[str] = (),
) -> None:
    """Hide named resources from client configuration catalogs without disabling runtime use."""
    extension_contribution_registry.register_catalog_exposure_policy(
        policy_id,
        hidden_tools=hidden_tools,
        hidden_artifacts=hidden_artifacts,
    )


def register_agent_relationship_defaults(
    parent_agent_name: str,
    child_agent_names: Iterable[str],
    *,
    excluded_child_agent_names: Iterable[str] = (),
) -> None:
    """Contribute installation-owned additions and exclusions to the system-agent graph."""
    extension_contribution_registry.register_agent_relationship_defaults(
        parent_agent_name, child_agent_names, excluded_child_agent_names=excluded_child_agent_names
    )


def register_api_router(
    router_id: str,
    router: APIRouter,
    *,
    mount: ExtensionApiRouterMount,
    public_routes: Mapping[tuple[str, str], str] | None = None,
) -> None:
    """Register an extension router under the explicit API v1 or fixed-path namespace.

    Every route must depend on the host's principal check (``Depends(get_current_principal)`` or
    ``get_current_user`` from ``app.extension_api``). A route that is deliberately public, or verifies its own
    credential, is listed in ``public_routes`` as ``{("GET", "/router/path"): "why no principal is needed"}``.
    """
    extension_contribution_registry.register_api_router(router_id, router, mount=mount, public_routes=public_routes)


def register_agent_artifact_defaults(agent_name: str, artifact_names: Iterable[str]) -> None:
    """Add default artifact assignments for a code-registered extension agent."""
    extension_contribution_registry.register_agent_artifact_defaults(agent_name, artifact_names)


def register_streaming_tags(
    owner_id: str,
    *,
    buffered_tags: Iterable[str] = (),
    unbuffered_tags: Iterable[str] = (),
) -> None:
    """Declare extension-owned UI tags and whether their bodies are buffered."""
    extension_contribution_registry.register_streaming_tags(
        owner_id,
        buffered_tags=buffered_tags,
        unbuffered_tags=unbuffered_tags,
    )


def register_readiness_check(check_id: str, check: ExtensionReadinessCheck) -> None:
    """Register a synchronous, side-effect-free configuration check."""
    extension_contribution_registry.register_readiness_check(check_id, check)


def register_client(client_name: str, singleton: BaseClientSingleton) -> None:
    """Contribute a client that takes ownership after built-in discovery."""
    extension_contribution_registry.register_client(client_name, singleton)


def register_scheduled_job(
    job_type: str,
    *,
    schedule: str,
    timezone: str,
    handler: ExtensionScheduledJobHandler,
) -> None:
    """Register one extension-owned scheduled job definition and handler."""
    extension_contribution_registry.register_scheduled_job(
        job_type,
        schedule=schedule,
        timezone=timezone,
        handler=handler,
    )


def register_shutdown_hook(hook_id: str, hook: ExtensionShutdownHook) -> None:
    """Register one bounded async cleanup callback owned by an extension."""
    extension_contribution_registry.register_shutdown_hook(hook_id, hook)


def register_platform_model_policy(
    policy_id: str,
    *,
    model_specs: Mapping[str, ModelSpec],
    platform_model_replacements: Mapping[str, str],
    production_model_pricing: Mapping[str, ExtensionModelPricingSource] | None = None,
) -> None:
    """Contribute specs, replacements, and explicit production pricing authorization."""
    extension_contribution_registry.register_platform_model_policy(
        policy_id,
        model_specs=model_specs,
        platform_model_replacements=platform_model_replacements,
        production_model_pricing=production_model_pricing,
    )


__all__ = [
    "ExtensionApiRouterMount",
    "ExtensionContributionError",
    "ExtensionModelPricingSource",
    "ExtensionReadinessCheck",
    "ExtensionScheduledJobHandler",
    "ExtensionShutdownHook",
    "register_agent_artifact_defaults",
    "register_agent_relationship_defaults",
    "register_agent_tool_defaults",
    "register_api_router",
    "register_catalog_exposure_policy",
    "register_client",
    "register_platform_model_policy",
    "register_readiness_check",
    "register_resource_policy",
    "register_scheduled_job",
    "register_shutdown_hook",
    "register_streaming_tags",
    "register_agent_team_wiki",
    "register_tool_runtime_policy",
]
