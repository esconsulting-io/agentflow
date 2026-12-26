from __future__ import annotations

import importlib
import inspect
from pathlib import Path

from pydantic import BaseModel

from agentflow_core.extensions import AgentFlowAPI
from agentflow_core.extensions.api.agents import AgentFactory
from scripts import check_extension_api as api


class _Principal(BaseModel):
    subject: str
    scope: _Scope | None = None


class _Scope(BaseModel):
    name: str


def _sym(kind: str, *params: str) -> dict[str, object]:
    return {"kind": kind, "params": list(params)}


def test_additive_changes_are_not_breaking() -> None:
    old = {"m.f": _sym("callable", "a:positional_or_keyword")}
    new = {
        "m.f": _sym("callable", "a:positional_or_keyword", "b:keyword_only?"),
        "m.g": _sym("callable"),
    }

    assert api.breaking_changes(old, new) == []


def test_removals_and_tightening_are_breaking() -> None:
    old = {
        "m.gone": _sym("callable"),
        "m.kind": _sym("class"),
        "m.f": _sym("callable", "a:positional_or_keyword", "b:keyword_only?", "c:keyword_only?"),
    }
    new = {
        "m.kind": _sym("callable"),
        "m.f": _sym("callable", "a:keyword_only", "b:keyword_only", "d:keyword_only"),
    }

    assert api.breaking_changes(old, new) == [
        "m.f: parameter 'a' kind changed",
        "m.f: parameter 'b' became required",
        "m.f: parameter 'c' removed",
        "m.f: new required parameter 'd'",
        "m.gone: removed",
        "m.kind: kind class -> callable",
    ]


def test_examples_and_doc_blocks_must_import_public_roots(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(
        "text\n\n```python\nfrom agentflow_core.extensions.api.tools import tool\nfrom "
        "agentflow_core.config.settings import X\n```\n"
        "```python\n... not python ...\n```\n",
        encoding="utf-8",
    )
    package = tmp_path / "examples" / "demo" / "demo"
    package.mkdir(parents=True)
    (package / "agent.py").write_text(
        "from demo.tools import helper\nfrom agentflow_core.app.extension_api import get_current_user\n"
        "import agentflow_core.plugins\n",
        encoding="utf-8",
    )

    assert sorted(api.private_imports(tmp_path)) == [
        ("docs/guide.md", 5, "agentflow_core.config.settings"),
        ("examples/demo/demo/agent.py", 3, "agentflow_core.plugins"),
    ]


def test_public_roots_may_not_import_private_modules_or_names() -> None:
    source = (
        "from __future__ import annotations\n"
        "from agentflow_core.app.endpoints.artifact_response import ArtifactResponse\n"
        "from agentflow_core.app.endpoints._artifact_response import artifact_to_response\n"
        "from agentflow_core.app.endpoints import _podcast_voice_catalog, artifacts\n"
        "from ._internal import helper\n"
        "from ..core import _hidden\n"
        "import agentflow_core._private.thing\n"
    )

    assert api.imported_private_modules(source, "agentflow_core.extensions.api") == [
        (3, "agentflow_core.app.endpoints._artifact_response"),
        (4, "agentflow_core.app.endpoints._podcast_voice_catalog"),
        (5, "agentflow_core.extensions.api._internal"),
        (6, "agentflow_core.extensions.core._hidden"),
        (7, "agentflow_core._private.thing"),
    ]


def test_model_with_a_forward_reference_reports_its_real_constructor() -> None:
    assert api.describe(_Principal) == {"kind": "class", "params": ["subject:keyword_only", "scope:keyword_only?"]}


def test_repository_surface_matches_snapshot() -> None:
    assert api.main([]) == 0


def test_setup_exposes_every_public_registration_function_with_its_signature():
    functions = {
        name: getattr(module, name)
        for path in api.public_modules()
        for module in [importlib.import_module(path)]
        for name in module.__all__
        if name.startswith("register_")
    }
    af = AgentFlowAPI()
    targets = {
        "register_agent_tool_defaults": af.agents.tool_defaults,
        "register_agent_artifact_defaults": af.agents.artifact_defaults,
        "register_agent_relationship_defaults": af.agents.relationship_defaults,
        "register_agent_team_wiki": af.agents.team_wiki,
        "register_client": af.tools.client,
        "register_cached_tool": af.tools.cached,
        "register_tool_runtime_policy": af.tools.runtime_policy,
        "register_api_router": af.routes.add,
        "register_admin_auth_provider": af.auth.admin_provider,
        "register_machine_auth_provider": af.auth.machine_provider,
        "register_runtime_auth_provider": af.auth.runtime_provider,
        "register_request_user_profile_provider": af.auth.request_user_profile,
        "register_scope_directory_provider": af.scopes.directory,
        "register_scope_resolver": af.scopes.resolver,
        "register_tenant_mapping_provider": af.scopes.tenant_mapping,
        "register_settings_section": af.settings.section,
        "register_mention_definitions": af.mentions.definitions,
        "register_mention_provider": af.mentions.provider,
        "register_placeholder_mention_provider": af.mentions.placeholder_provider,
        "register_integration_manifest": af.integrations.manifest,
        "register_integration_manifest_bindings": af.integrations.manifest_bindings,
        "register_integration_probe": af.integrations.probe,
        "register_native_integration_provisioner": af.integrations.native_provisioner,
        "register_shared_integration_provider": af.integrations.shared_provider,
        "register_shared_integration_requirement": af.integrations.shared_requirement,
        "register_integration_availability_resolver": af.integrations.availability_resolver,
        "register_catalog_exposure_policy": af.policies.catalog_exposure,
        "register_resource_policy": af.policies.resource,
        "register_platform_model_policy": af.policies.platform_model,
        "register_public_fetch_policy": af.policies.public_fetch,
        "register_budget_guardrail_identity_contributor": af.budgets.guardrail_identity_contributor,
        "register_budget_policy_template_default": af.budgets.policy_template_default,
        "register_budget_primary_context_provider": af.budgets.primary_context_provider,
        "register_budget_reporting_entitlement_provider": af.budgets.reporting_entitlement_provider,
        "register_budget_reporting_subject_label_provider": af.budgets.reporting_subject_label_provider,
        "register_scoped_budget_definition_validator": af.budgets.scoped_definition_validator,
        "register_scoped_budget_funding_resolver": af.budgets.scoped_funding_resolver,
        "register_scoped_cache_coverage": af.budgets.scoped_cache_coverage,
        "register_readiness_check": af.lifecycle.readiness_check,
        "register_scheduled_job": af.lifecycle.scheduled_job,
        "register_shutdown_hook": af.lifecycle.shutdown_hook,
        "register_workflow_event_provider": af.events.workflow_provider,
        "register_streaming_tags": af.events.streaming_tags,
        "register_eval_environment": af.evals.environment,
        "register_slack_action": af.slack.action,
        "register_slack_view_action": af.slack.view_action,
        "register_slack_view_submission": af.slack.view_submission,
    }
    assert targets == functions
    add = inspect.signature(af.agents.add)
    implementation = inspect.signature(AgentFactory.register_implementation)
    assert list(add.parameters) == [*implementation.parameters, "tools"]
    assert add.parameters["tools"].kind == inspect.Parameter.KEYWORD_ONLY
    for name, parameter in implementation.parameters.items():
        assert add.parameters[name].kind == parameter.kind
        assert add.parameters[name].default == parameter.default
