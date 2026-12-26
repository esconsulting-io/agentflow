"""Typed access to the public registration functions during extension setup.

Properties return the functions themselves, preserving signatures, documentation and
validation. Resolve capability modules only when an author uses that capability.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from agentflow_core import extensions

if TYPE_CHECKING:
    from agentflow_core.extensions.api.agents import Agent


class _Agents:
    __slots__ = ()

    @staticmethod
    def add(agent_name: str, implementation_class: type[Agent], *, tools: Iterable[str] | None = None) -> None:
        """Register an implementation, then optionally assign its default tools."""
        from agentflow_core.extensions.api import agents  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        agents.AgentFactory.register_implementation(agent_name, implementation_class)
        if tools is not None:
            extensions.register_agent_tool_defaults(agent_name, tools)

    @property
    def tool_defaults(self):
        return extensions.register_agent_tool_defaults

    @property
    def artifact_defaults(self):
        return extensions.register_agent_artifact_defaults

    @property
    def relationship_defaults(self):
        return extensions.register_agent_relationship_defaults

    @property
    def team_wiki(self):
        return extensions.register_agent_team_wiki


class _Tools:
    __slots__ = ()

    @property
    def client(self):
        return extensions.register_client

    @property
    def cached(self):
        from agentflow_core.extensions.api import tools  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return tools.register_cached_tool

    @property
    def runtime_policy(self):
        return extensions.register_tool_runtime_policy


class _Routes:
    __slots__ = ()

    @property
    def add(self):
        return extensions.register_api_router


class _Auth:
    __slots__ = ()

    @property
    def admin_provider(self):
        return extensions.register_admin_auth_provider

    @property
    def machine_provider(self):
        return extensions.register_machine_auth_provider

    @property
    def runtime_provider(self):
        return extensions.register_runtime_auth_provider

    @property
    def request_user_profile(self):
        return extensions.register_request_user_profile_provider


class _Scopes:
    __slots__ = ()

    @property
    def directory(self):
        return extensions.register_scope_directory_provider

    @property
    def resolver(self):
        return extensions.register_scope_resolver

    @property
    def tenant_mapping(self):
        return extensions.register_tenant_mapping_provider


class _Settings:
    __slots__ = ()

    @property
    def section(self):
        return extensions.register_settings_section


class _Mentions:
    __slots__ = ()

    @property
    def definitions(self):
        from agentflow_core.extensions.api import mentions  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return mentions.register_mention_definitions

    @property
    def provider(self):
        from agentflow_core.extensions.api import mentions  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return mentions.register_mention_provider

    @property
    def placeholder_provider(self):
        from agentflow_core.extensions.api import mentions  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return mentions.register_placeholder_mention_provider


class _Integrations:
    __slots__ = ()

    @property
    def manifest(self):
        return extensions.register_integration_manifest

    @property
    def manifest_bindings(self):
        return extensions.register_integration_manifest_bindings

    @property
    def probe(self):
        return extensions.register_integration_probe

    @property
    def native_provisioner(self):
        return extensions.register_native_integration_provisioner

    @property
    def shared_provider(self):
        return extensions.register_shared_integration_provider

    @property
    def shared_requirement(self):
        from agentflow_core.extensions.api import integrations  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return integrations.register_shared_integration_requirement

    @property
    def availability_resolver(self):
        from agentflow_core.extensions.api import integrations  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return integrations.register_integration_availability_resolver


class _Policies:
    __slots__ = ()

    @property
    def catalog_exposure(self):
        return extensions.register_catalog_exposure_policy

    @property
    def resource(self):
        return extensions.register_resource_policy

    @property
    def platform_model(self):
        return extensions.register_platform_model_policy

    @property
    def public_fetch(self):
        return extensions.register_public_fetch_policy


class _Budgets:
    __slots__ = ()

    @property
    def guardrail_identity_contributor(self):
        return extensions.register_budget_guardrail_identity_contributor

    @property
    def policy_template_default(self):
        return extensions.register_budget_policy_template_default

    @property
    def scoped_cache_coverage(self):
        return extensions.register_scoped_cache_coverage

    @property
    def primary_context_provider(self):
        return extensions.register_budget_primary_context_provider

    @property
    def reporting_entitlement_provider(self):
        return extensions.register_budget_reporting_entitlement_provider

    @property
    def reporting_subject_label_provider(self):
        return extensions.register_budget_reporting_subject_label_provider

    @property
    def scoped_definition_validator(self):
        return extensions.register_scoped_budget_definition_validator

    @property
    def scoped_funding_resolver(self):
        return extensions.register_scoped_budget_funding_resolver


class _Lifecycle:
    __slots__ = ()

    @property
    def readiness_check(self):
        return extensions.register_readiness_check

    @property
    def scheduled_job(self):
        return extensions.register_scheduled_job

    @property
    def shutdown_hook(self):
        return extensions.register_shutdown_hook


class _Events:
    __slots__ = ()

    @property
    def workflow_provider(self):
        return extensions.register_workflow_event_provider

    @property
    def streaming_tags(self):
        return extensions.register_streaming_tags


class _Evals:
    __slots__ = ()

    @property
    def environment(self):
        return extensions.register_eval_environment


class _Slack:
    __slots__ = ()

    @property
    def action(self):
        from agentflow_core.extensions.api import slack  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return slack.register_slack_action

    @property
    def view_action(self):
        from agentflow_core.extensions.api import slack  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return slack.register_slack_view_action

    @property
    def view_submission(self):
        from agentflow_core.extensions.api import slack  # noqa: PLC0415  # LAYER-1[public-export]: defer runtime

        return slack.register_slack_view_submission


class AgentFlowAPI:
    """Registration groups supplied to an extension's synchronous setup callback."""

    __slots__ = ()
    agents = _Agents()
    tools = _Tools()
    routes = _Routes()
    auth = _Auth()
    scopes = _Scopes()
    settings = _Settings()
    mentions = _Mentions()
    integrations = _Integrations()
    policies = _Policies()
    budgets = _Budgets()
    lifecycle = _Lifecycle()
    events = _Events()
    evals = _Evals()
    slack = _Slack()
