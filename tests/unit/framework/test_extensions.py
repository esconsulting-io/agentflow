from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from importlib.metadata import PackageNotFoundError
from pathlib import Path
import sys
from types import ModuleType

from pydantic import BaseModel
import pytest

from agentflow_core import base_client as base_client_module, content_paths
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.base_client import BaseClientSingleton, get_client
from agentflow_core.budget.scoped_config import BudgetScopedConfigSection, budget_scoped_config_section
from agentflow_core.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from agentflow_core.content_sources.registry import ExtensionRegistry
from agentflow_core.extensions import (
    AgentFlowAPI,
    AgentFlowExtension,
    ExtensionApiRouterMount,
    InvalidExtensionError,
    RequestUserProfile,
    ScopeLevel,
    SettingsField,
    SettingsSection,
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    SharedIntegrationProviderUnavailableError,
    WorkflowEventProviderUnavailableError,
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    read_settings,
    register_api_router,
    register_catalog_exposure_policy,
    register_client,
    register_platform_model_policy,
    register_resource_policy,
    register_scheduled_job,
    register_scope_directory_provider,
    register_settings_section,
    register_shared_integration_provider,
    register_streaming_tags,
    register_workflow_event_provider,
)
from agentflow_core.extensions.api.validation import require_tenant_name
from agentflow_core.extensions.contributions import (
    ExtensionContributionError,
    ExtensionContributionRegistry,
    ExtensionModelPricingSource,
    ExtensionReadinessError,
    extension_contribution_registry,
    register_agent_artifact_defaults,
    register_agent_relationship_defaults,
    register_agent_tool_defaults,
    register_readiness_check,
)
from agentflow_core.extensions.loader import (
    ExtensionLoadError,
    ExtensionLoadResult,
    load_configured_extensions,
    load_extensions,
)
from agentflow_core.integrations.shared_provider import shared_integration_provider_registry
from agentflow_core.llm.model_registry import (
    ModelSpec,
    SupportedModelId,
    get_default_enabled_model_ids,
    get_extension_model_pricing_provenance,
    get_model_catalog_ids,
    get_model_category,
    get_model_spec,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    is_supported_model,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins import AuthPrincipal, ScopeOption, ScopePath, ScopeRef
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.plugins.registry import PluginProviderSelection, PluginRegistry, plugin_registry
from agentflow_core.plugins.request_profiles import request_user_profile_provider_registry
from agentflow_core.plugins.workflow_events import workflow_event_provider_registry
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverrideService
from agentflow_core.security.public_fetch_policy import (
    restore_public_fetch_policies,
    snapshot_public_fetch_policies,
)
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS, get_supported_byo_model_ids
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from agentflow_core.tools.registry import tool_registry


def test_auth_principal_accepts_provider_neutral_asserted_scope_without_metadata_conventions() -> None:
    asserted_scope = ScopePath(
        segments=(
            ScopeOption(
                ref=ScopeRef(provider="customer", scope_type="organization", scope_id="org-1"),
                display_name="Organization",
            ),
            ScopeOption(
                ref=ScopeRef(provider="customer", scope_type="workspace", scope_id="workspace-1"),
                display_name="Workspace",
                parent_ref=ScopeRef(provider="customer", scope_type="organization", scope_id="org-1"),
            ),
        )
    )

    principal = AuthPrincipal(
        provider="customer",
        issuer="https://issuer.example",
        subject="user-1",
        asserted_scope=asserted_scope,
        metadata={"unrelated": True},
    )

    assert principal.asserted_scope == asserted_scope
    assert principal.asserted_scope.leaf.scope_type == "workspace"


def _remove_modules(module_prefix: str) -> None:
    for name in list(sys.modules):
        if name == module_prefix or name.startswith(f"{module_prefix}."):
            sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def restore_extension_contributions():
    contribution_snapshot = extension_contribution_registry.snapshot()
    public_fetch_policy_snapshot = snapshot_public_fetch_policies()
    request_user_profile_provider_snapshot = request_user_profile_provider_registry.snapshot()
    shared_integration_provider_snapshot = shared_integration_provider_registry.snapshot()
    workflow_event_provider_snapshot = workflow_event_provider_registry.snapshot()
    provider_snapshot = plugin_registry.snapshot()
    client_snapshot = dict(base_client_module._client_registry)
    extension_contribution_registry.restore(ExtensionContributionRegistry().snapshot())
    try:
        yield
    finally:
        extension_contribution_registry.restore(contribution_snapshot)
        restore_public_fetch_policies(public_fetch_policy_snapshot)
        request_user_profile_provider_registry.restore(request_user_profile_provider_snapshot)
        shared_integration_provider_registry.restore(shared_integration_provider_snapshot)
        workflow_event_provider_registry.restore(workflow_event_provider_snapshot)
        plugin_registry.restore(provider_snapshot)
        base_client_module._client_registry.clear()
        base_client_module._client_registry.update(client_snapshot)


class _SharedIntegrationProvider:
    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        return SharedIntegrationActionResult(
            ok=True,
            data={"action": request.action},
            owner_platform="customer",
            error=None,
            reason_code=None,
        )

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        return SharedIntegrationGrantResult(grants=())


class _WorkflowEventProvider:
    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
        return {"tool_name": tool_name}

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        return WorkflowEventWaitHandle(workflow_id=request.continuation_id, workflow_run_id=request.idempotency_key)

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        return None


class _NamedClientSingleton(BaseClientSingleton[str]):
    def __init__(self, value: str) -> None:
        super().__init__(str, name="customer_runtime")
        self._value = value

    async def _initialize(self) -> None:
        self._instance = self._value
        self._is_initialized = True


async def _scheduled_job_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
    return {"processed": 0}


def test_configured_extension_providers_own_optional_runtime_contracts() -> None:
    shared_provider = _SharedIntegrationProvider()
    workflow_provider = _WorkflowEventProvider()
    shared_integration_provider_registry.restore(None)
    workflow_event_provider_registry.restore(None)
    module_name = "customer_provider_extension"
    module = ModuleType(module_name)

    def register() -> None:
        register_shared_integration_provider(shared_provider)
        register_workflow_event_provider(workflow_provider)

    module.extension = AgentFlowExtension(id="customer-provider", version="1.0.0", register=register)
    sys.modules[module_name] = module
    try:
        load_configured_extensions(
            module_names=[module_name],
            provider_selection=PluginProviderSelection(),
            registry=ExtensionRegistry(),
            provider_registry=PluginRegistry(),
        )

        assert shared_integration_provider_registry.require() is shared_provider
        assert workflow_event_provider_registry.require() is workflow_provider
    finally:
        _remove_modules(module_name)


def test_extension_agent_relationship_defaults_are_additive_and_strict() -> None:
    register_agent_relationship_defaults("CustomerAgent", {"DefaultSubAgent"})
    register_agent_relationship_defaults("CustomerAgent", {"ResearchAgent"})
    register_agent_relationship_defaults("MainAgent", (), excluded_child_agent_names=("ResearchAgent",))

    assert extension_contribution_registry.agent_relationship_defaults() == {
        "CustomerAgent": frozenset({"DefaultSubAgent", "ResearchAgent"})
    }
    assert extension_contribution_registry.agent_relationship_exclusions() == {
        "MainAgent": frozenset({"ResearchAgent"})
    }
    known_names = {"MainAgent", "CustomerAgent", "DefaultSubAgent", "ResearchAgent"}
    extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=known_names)

    with pytest.raises(ExtensionContributionError, match="unregistered agents"):
        extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names={"CustomerAgent"})
    with pytest.raises(ExtensionContributionError, match="own child"):
        register_agent_relationship_defaults("CustomerAgent", {"CustomerAgent"})
    for invalid_names in ("ResearchAgent", (" ResearchAgent",), ("ResearchAgent\n",)):
        with pytest.raises(ExtensionContributionError, match="exact AgentFlow agent names"):
            register_agent_relationship_defaults("MainAgent", (), excluded_child_agent_names=invalid_names)

    snapshot = extension_contribution_registry.snapshot()
    register_agent_relationship_defaults("MainAgent", (), excluded_child_agent_names=("MissingAgent",))
    with pytest.raises(ExtensionContributionError, match="MissingAgent"):
        extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=known_names)
    extension_contribution_registry.restore(snapshot)
    register_agent_relationship_defaults("MainAgent", {"ResearchAgent"})
    with pytest.raises(ExtensionContributionError, match="contradict exclusions"):
        extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=known_names)
    extension_contribution_registry.restore(snapshot)
    extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=known_names)
    assert extension_contribution_registry.agent_relationship_defaults() == {
        "CustomerAgent": frozenset({"DefaultSubAgent", "ResearchAgent"})
    }
    assert extension_contribution_registry.agent_relationship_exclusions() == {
        "MainAgent": frozenset({"ResearchAgent"})
    }


def test_scoped_config_reader_follows_shared_registry_restore_and_ignores_private_registries() -> None:
    class ExtraSection(BudgetScopedConfigSection):
        section = "extra"

    extra = ExtraSection()
    private = ExtensionContributionRegistry()
    private.register_scoped_config_section(extra)
    assert private.scoped_config_sections()["extra"] is extra
    changed = ScopedConfigOverrideService._changed_sections
    document = {"budget": {}, "extra": {}}
    assert changed({}, document) == (budget_scoped_config_section,)

    snapshot = extension_contribution_registry.snapshot()
    extension_contribution_registry.register_scoped_config_section(extra)
    assert changed({}, document) == (budget_scoped_config_section, extra)
    with pytest.raises(ExtensionContributionError, match="already has an owner"):
        extension_contribution_registry.register_scoped_config_section(ExtraSection())
    extension_contribution_registry.restore(snapshot)
    assert changed({}, document) == (budget_scoped_config_section,)


def test_catalog_exposure_policies_union_and_accept_unknown_roll_forward_names() -> None:
    register_catalog_exposure_policy(
        "installation.catalog",
        hidden_tools={"future_tool"},
        hidden_artifacts={"future_artifact"},
    )
    register_catalog_exposure_policy(
        "second.catalog",
        hidden_tools={"future_tool", "other_tool"},
    )
    register_catalog_exposure_policy(
        "installation.catalog",
        hidden_tools={"future_tool"},
        hidden_artifacts={"future_artifact"},
    )

    assert [policy.policy_id for policy in extension_contribution_registry.catalog_exposure_policies()] == [
        "installation.catalog",
        "second.catalog",
    ]
    assert extension_contribution_registry.hidden_catalog_tool_names() == frozenset({"future_tool", "other_tool"})
    assert extension_contribution_registry.hidden_catalog_artifact_names() == frozenset({"future_artifact"})
    assert not is_tool_exposed_in_catalog("future_tool")
    assert is_tool_exposed_in_catalog("unrelated_tool")
    assert not is_artifact_exposed_in_catalog("future_artifact")


def test_catalog_exposure_policy_rejects_conflicting_duplicate_id() -> None:
    register_catalog_exposure_policy("installation.catalog", hidden_tools={"first_tool"})

    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_catalog_exposure_policy("installation.catalog", hidden_tools={"second_tool"})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"policy_id": "Bad Policy", "hidden_tools": {"valid_tool"}},
        {"policy_id": "empty.catalog"},
        {"policy_id": "string.catalog", "hidden_tools": "valid_tool"},
        {"policy_id": "duplicate.catalog", "hidden_tools": ["valid_tool", "valid_tool"]},
        {"policy_id": "tool.catalog", "hidden_tools": {"Invalid-Tool"}},
        {"policy_id": "artifact.catalog", "hidden_artifacts": {"Invalid Artifact"}},
    ],
)
def test_catalog_exposure_policy_rejects_ambiguous_contracts(kwargs) -> None:
    with pytest.raises(ExtensionContributionError):
        register_catalog_exposure_policy(**kwargs)


def test_core_does_not_install_shared_integration_or_workflow_event_providers() -> None:
    shared_integration_provider_registry.restore(None)
    workflow_event_provider_registry.restore(None)

    load_configured_extensions(
        module_names=[],
        provider_selection=PluginProviderSelection(),
        registry=ExtensionRegistry(),
        provider_registry=PluginRegistry(),
    )

    assert shared_integration_provider_registry.snapshot() is None
    assert workflow_event_provider_registry.snapshot() is None
    with pytest.raises(SharedIntegrationProviderUnavailableError, match="no shared integration provider"):
        shared_integration_provider_registry.require()
    with pytest.raises(WorkflowEventProviderUnavailableError, match="external event waits are unavailable"):
        workflow_event_provider_registry.require()


def test_extension_registers_strict_scheduled_jobs_in_deterministic_order() -> None:
    register_scheduled_job(
        "weekly_digest",
        schedule="0 8 * * 1",
        timezone="Asia/Dubai",
        handler=_scheduled_job_handler,
    )
    register_scheduled_job(
        "account_refresh",
        schedule="0 6 * * *",
        timezone="UTC",
        handler=_scheduled_job_handler,
    )
    register_scheduled_job(
        "weekly_digest",
        schedule="0 8 * * 1",
        timezone="Asia/Dubai",
        handler=_scheduled_job_handler,
    )

    contributions = extension_contribution_registry.scheduled_jobs()

    assert [contribution.job_type for contribution in contributions] == ["account_refresh", "weekly_digest"]
    assert contributions[1].schedule == "0 8 * * 1"
    assert contributions[1].timezone == "Asia/Dubai"
    assert contributions[1].handler is _scheduled_job_handler


@pytest.mark.parametrize(
    ("kwargs", "message"),
    (
        (
            {"job_type": "AccountRefresh", "schedule": "0 6 * * *", "timezone": "UTC"},
            "lowercase snake_case",
        ),
        (
            {"job_type": "account_refresh", "schedule": "0  6 * * *", "timezone": "UTC"},
            "exact valid 5-field cron",
        ),
        (
            {"job_type": "account_refresh", "schedule": "0 6 * * * *", "timezone": "UTC"},
            "exact valid 5-field cron",
        ),
        (
            {"job_type": "account_refresh", "schedule": "0 6 * * *", "timezone": "Mars/Olympus"},
            "valid IANA timezone",
        ),
        (
            {"job_type": "account_refresh", "schedule": "0 0 31 2 *", "timezone": "UTC"},
            "future occurrence",
        ),
    ),
)
def test_extension_scheduled_jobs_reject_ambiguous_contracts(kwargs, message) -> None:
    with pytest.raises(ExtensionContributionError, match=message):
        register_scheduled_job(**kwargs, handler=_scheduled_job_handler)


def test_extension_scheduled_jobs_reject_different_duplicate_owners() -> None:
    async def replacement(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 1}

    register_scheduled_job(
        "account_refresh",
        schedule="0 6 * * *",
        timezone="UTC",
        handler=_scheduled_job_handler,
    )

    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_scheduled_job(
            "account_refresh",
            schedule="0 6 * * *",
            timezone="UTC",
            handler=replacement,
        )


def test_extension_scheduled_jobs_require_async_handlers() -> None:
    def sync_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    with pytest.raises(ExtensionContributionError, match="async callable"):
        register_scheduled_job(
            "account_refresh",
            schedule="0 6 * * *",
            timezone="UTC",
            handler=sync_handler,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    (
        ({"id": "demo", "version": "1.0.0", "register": lambda: None, "requires_core": "latest"}, "PEP 440"),
        ({"id": "demo", "version": "1.0.0", "register": lambda: None, "requires_core": ""}, "non-empty exact string"),
        ({"id": "Contoso", "version": "1.0.0", "register": lambda: None}, "lowercase kebab-case"),
        ({"id": "contoso", "version": "latest", "register": lambda: None}, "semantic version"),
        ({"id": "contoso", "version": "1.0.0"}, "setup, register, content_root, migrations"),
        ({"id": "demo", "version": "1.0.0", "setup": False}, "extension setup must be callable"),
        (
            {"id": "demo", "version": "1.0.0", "register": lambda: None, "setup": lambda _af: None},
            "extension 'demo' cannot define both register and setup",
        ),
        (
            {"id": "test", "version": "1.0.0", "register": lambda: None, "tenant_chat_settings": "false"},
            "must be a boolean",
        ),
    ),
)
def test_extension_descriptor_rejects_ambiguous_identity(kwargs, message):
    with pytest.raises(InvalidExtensionError, match=message):
        AgentFlowExtension(**kwargs)


@pytest.mark.parametrize("use_setup", [True, False])
@pytest.mark.parametrize("tools", [("pick_greeting",), ()])
def test_agent_setup_matches_registration_even_if_defaults_fail(monkeypatch, use_setup, tools):
    from agentflow_core.extensions.api.agents import Agent

    class GreetingAgent(Agent):
        pass

    def register():
        AgentFactory.register_implementation("GreetingAgent", GreetingAgent)
        register_agent_tool_defaults("GreetingAgent", tools)

    def setup(af: AgentFlowAPI):
        af.agents.add("GreetingAgent", GreetingAgent, tools=tools)

    module = ModuleType("greeting_extension")
    module.extension = AgentFlowExtension(
        "greetings", "1.0.0", None if use_setup else register, setup=setup if use_setup else None
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    registry = ExtensionRegistry()
    previous = AgentFactory.list_implementations()
    try:
        if tools:
            result = load_extensions([module.__name__], registry=registry)
            assert next(result.summaries()) == ("Extension greetings 1.0.0\n  Added: 1 agent", False)
            assert extension_contribution_registry.agent_tool_defaults()["GreetingAgent"] == set(tools)
        else:
            with pytest.raises(ExtensionLoadError, match="must not both be empty"):
                load_extensions([module.__name__], registry=registry)
            assert "GreetingAgent" not in extension_contribution_registry.agent_tool_defaults()
        assert AgentFactory.list_implementations()["GreetingAgent"] is GreetingAgent
    finally:
        AgentFactory.clear_registrations_for_testing()
        for name, implementation in previous.items():
            AgentFactory.register_implementation(name, implementation)


@pytest.mark.parametrize("asynchronous", [True, False])
def test_setup_must_complete_synchronously_without_a_result(monkeypatch, asynchronous):
    async def async_setup(_af):
        pass

    module = ModuleType("invalid_setup")
    module.extension = AgentFlowExtension(
        "invalid-setup", "1.0.0", setup=async_setup if asynchronous else lambda _af: 1
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with pytest.raises(ExtensionLoadError, match="setup callbacks must be synchronous and return None"):
        load_extensions([module.__name__], registry=ExtensionRegistry())


def test_extension_descriptor_owns_every_supported_content_root(tmp_path: Path):
    content_root = tmp_path / "content"
    for subdir in (
        "prompts",
        "artifacts",
        "skills",
        "knowledge_bases",
        "mentions",
        "entity_resolvers",
    ):
        (content_root / subdir).mkdir(parents=True)

    registry = ExtensionRegistry()
    descriptor = AgentFlowExtension(id="full-surface", version="1.0.0", content_root=content_root.resolve())
    module_path = tmp_path / "full_surface_extension.py"
    module_path.write_text(
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "from pathlib import Path\n"
        "extension = AgentFlowExtension(\n"
        "    id='full-surface',\n"
        "    version='1.0.0',\n"
        f"    content_root=Path({str(content_root)!r}),\n"
        ")\n",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    try:
        result = load_extensions(["full_surface_extension"], registry=registry)
        assert result.loaded_extensions[0].descriptor == descriptor

        from agentflow_core.content_sources.registry import extension_registry

        registry_snapshot = extension_registry.snapshot()
        extension_registry.restore(registry.snapshot())
        try:
            assert content_paths.extension_content_roots("prompts") == (content_root / "prompts",)
            assert content_paths.extension_content_roots("artifacts") == (content_root / "artifacts",)
            assert content_paths.extension_content_roots("skills") == (content_root / "skills",)
            assert content_paths.extension_content_roots("knowledge_bases") == (content_root / "knowledge_bases",)
            assert content_paths.extension_content_roots("mentions") == (content_root / "mentions",)
            assert content_paths.extension_content_roots("entity_resolvers") == (content_root / "entity_resolvers",)
        finally:
            extension_registry.restore(registry_snapshot)
    finally:
        sys.path.remove(str(tmp_path))
        _remove_modules("full_surface_extension")


def test_extension_descriptors_expose_all_content_roots_before_registration_callbacks(tmp_path: Path):
    registry = ExtensionRegistry()
    observed_roots: list[tuple[Path, ...]] = []
    module_names = ("first_content_extension", "second_content_extension")

    for index, module_name in enumerate(module_names, start=1):
        content_root = tmp_path / f"content-{index}"
        (content_root / "prompts").mkdir(parents=True)
        module = ModuleType(module_name)
        module.extension = AgentFlowExtension(
            id=f"content-{index}",
            version="1.0.0",
            register=lambda: observed_roots.append(registry.content_roots()),
            content_root=content_root.resolve(),
        )
        sys.modules[module_name] = module

    try:
        result = load_extensions(module_names, registry=registry)

        expected_roots = tuple((tmp_path / f"content-{index}").resolve() for index in (1, 2))
        assert result.loaded_count == 2
        assert observed_roots == [expected_roots, expected_roots]
    finally:
        for module_name in module_names:
            sys.modules.pop(module_name, None)


@pytest.mark.parametrize("provide_auth", [True, False])
def test_reentrant_extension_loading_validates_only_completed_registration(provide_auth: bool):
    from agentflow_core.plugins.registry import PluginProviderNotFoundError

    registry = ExtensionRegistry()
    providers = PluginRegistry()
    selection = PluginProviderSelection(runtime_auth_provider="customer")
    module_name = "reentrant_provider_extension"
    module = ModuleType(module_name)
    completed: list[str] = []

    class CustomerAuth:
        async def authenticate(self, *, token: str) -> AuthPrincipal:
            return AuthPrincipal(provider="customer", issuer="https://issuer.example", subject=token)

    auth = CustomerAuth()

    def check_ready() -> None:
        if completed != ["registered"]:
            raise RuntimeError("Extension registration is incomplete")

    def load() -> ExtensionLoadResult:
        return load_configured_extensions(
            module_names=[module_name],
            provider_selection=selection,
            registry=registry,
            provider_registry=providers,
        )

    def register() -> None:
        register_readiness_check("customer.registration", check_ready)
        load()  # Import-time consumers may request the same composition again.
        if provide_auth:
            providers.register_provider("runtime_auth", "customer", auth)
        completed.append("registered")

    module.extension = AgentFlowExtension(id="reentrant-provider", version="1.0.0", register=register)
    sys.modules[module_name] = module
    try:
        if provide_auth:
            result = load()
            assert result.loaded_count == 1
            assert providers.get_runtime_auth_provider("customer") is auth
        else:
            with pytest.raises(PluginProviderNotFoundError, match="AGENTFLOW_RUNTIME_AUTH_PROVIDER is not registered"):
                load()
        assert completed == ["registered"]
    finally:
        sys.modules.pop(module_name, None)


@pytest.mark.asyncio
async def test_configured_extension_registers_auth_and_composition_contributions(tmp_path: Path, monkeypatch):
    package_root = tmp_path / "customer_extension"
    package_root.mkdir()
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "agent.py").write_text(
        """
from agentflow_core import Agent, agent


@agent(name="CustomerAgent", description="Customer-owned agent", icon="cpu_chip")
class CustomerAgent(Agent):
    pass
""".lstrip(),
        encoding="utf-8",
    )
    (package_root / "tools.py").write_text(
        """
from agentflow_core import tool


@tool(name="customer_lookup", description="Look up a customer record")
def customer_lookup(record_id: str) -> dict:
    return {"record_id": record_id}
""".lstrip(),
        encoding="utf-8",
    )
    (package_root / "extension.py").write_text(
        """
from fastapi import APIRouter

from agentflow_core.extensions import (
    AgentFlowExtension,
    ExtensionApiRouterMount,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    ProbeResult,
    RequestUserProfile,
)

api_router = APIRouter(prefix="/customer")


@api_router.get("/records/{record_id}")
async def get_record(record_id: str) -> dict[str, str]:
    return {"record_id": record_id}


async def probe(credentials):
    return ProbeResult(ok=True)


async def load_request_user_profile():
    return RequestUserProfile(title="Director", department="Product", is_manager=True)


def register():
    from customer_extension.agent import CustomerAgent
    from customer_extension import tools as _tools
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.extensions import (
        register_agent_tool_defaults,
        register_api_router,
        register_readiness_check,
            register_integration_manifest,
        register_integration_probe,
        register_request_user_profile_provider,
    )
    from agentflow_core.plugins import AuthPrincipal, register_runtime_auth_provider

    class RuntimeAuthProvider:
        async def authenticate(self, *, token, headers=None, metadata=None):
            return AuthPrincipal(provider="customer", issuer="https://issuer.example", subject=token or "anonymous")

    register_runtime_auth_provider("customer", RuntimeAuthProvider())
    register_request_user_profile_provider(load_request_user_profile)
    AgentFactory.register_implementation("CustomerAgent", CustomerAgent)
    register_agent_tool_defaults("CustomerAgent", {"customer_lookup"})
    register_api_router("customer.api", api_router, mount=ExtensionApiRouterMount.API_V1)
    register_integration_probe("customer_system", probe)
    register_integration_manifest(
        IntegrationManifest(
            provider_id="customer_system",
            display_name="Customer system",
            category="records",
            description="Customer record system.",
            auth_scheme="api_key",
            fields=(IntegrationField(
                field_id="api_key",
                key_id="customer_system_api_key",
                display_name="API key",
                env_vars=("CUSTOMER_SYSTEM_API_KEY",),
                description="Customer system key.",
            ),),
            docs_url="https://customer.example/docs",
            probe=IntegrationProbeBinding(probe_id="customer_system"),
            capabilities=("records",),
        )
    )
    register_readiness_check("customer.configuration", lambda: None)


extension = AgentFlowExtension(id="customer", version="1.2.3", register=register)
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    registry = ExtensionRegistry()
    agent_snapshot = AgentFactory.list_implementations()
    tool_snapshot = tool_registry.list_all_tools()
    from agentflow_core.integrations import manifests, probes

    manifest_snapshot = dict(manifests.INTEGRATION_MANIFESTS)
    external_key_snapshot = dict(manifests.EXTERNAL_API_KEY_PROVIDERS)
    key_location_snapshot = dict(manifests.INTEGRATION_KEY_LOCATIONS)
    probe_snapshot = dict(probes.INTEGRATION_PROBES)

    try:
        result = load_configured_extensions(
            module_names=["customer_extension.extension"],
            provider_selection=PluginProviderSelection(runtime_auth_provider="customer"),
            registry=registry,
            provider_registry=plugin_registry,
        )

        loaded = result.loaded_extensions[0]
        assert (loaded.descriptor.id, loaded.descriptor.version) == ("customer", "1.2.3")
        principal = await plugin_registry.get_runtime_auth_provider("customer").authenticate(token="subject")
        assert principal == AuthPrincipal(provider="customer", issuer="https://issuer.example", subject="subject")
        assert extension_contribution_registry.agent_tool_defaults() == {
            "CustomerAgent": frozenset({"customer_lookup"})
        }
        assert extension_contribution_registry.api_routers()[0].router_id == "customer.api"
        assert AgentFactory.is_registered("CustomerAgent")
        assert tool_registry.get_tool("customer_lookup") is not None
        assert manifests.get_integration_manifest("customer_system").probe.probe_id == "customer_system"
        assert "customer_system" in probes.INTEGRATION_PROBES
        profile_provider = request_user_profile_provider_registry.get()
        assert profile_provider is not None
        assert await profile_provider() == RequestUserProfile(
            title="Director",
            department="Product",
            is_manager=True,
        )

        repeated = load_configured_extensions(
            module_names=["customer_extension.extension"],
            provider_selection=PluginProviderSelection(runtime_auth_provider="customer"),
            registry=registry,
            provider_registry=plugin_registry,
        )
        assert repeated.loaded_extensions == result.loaded_extensions
    finally:
        AgentFactory.clear_registrations_for_testing()
        for name, implementation in agent_snapshot.items():
            AgentFactory.register_implementation(name, implementation)
        tool_registry.clear()
        for registered_tool in tool_snapshot:
            tool_registry.register_tool(registered_tool)
        manifests.INTEGRATION_MANIFESTS.clear()
        manifests.INTEGRATION_MANIFESTS.update(manifest_snapshot)
        manifests.EXTERNAL_API_KEY_PROVIDERS.clear()
        manifests.EXTERNAL_API_KEY_PROVIDERS.update(external_key_snapshot)
        manifests.INTEGRATION_KEY_LOCATIONS.clear()
        manifests.INTEGRATION_KEY_LOCATIONS.update(key_location_snapshot)
        probes.INTEGRATION_PROBES.clear()
        probes.INTEGRATION_PROBES.update(probe_snapshot)
        _remove_modules("customer_extension")


def test_extension_loader_rejects_missing_export_and_duplicate_ids(tmp_path: Path, monkeypatch):
    (tmp_path / "missing_export.py").write_text("VALUE = 1\n", encoding="utf-8")
    for name in ("one", "two"):
        (tmp_path / f"{name}.py").write_text(
            "from agentflow_core.extensions import AgentFlowExtension\n"
            "extension = AgentFlowExtension(id='duplicate', version='1.0.0', register=lambda: None)\n",
            encoding="utf-8",
        )
    monkeypatch.syspath_prepend(str(tmp_path))

    try:
        with pytest.raises(ExtensionLoadError, match="must export 'extension'"):
            load_extensions(["missing_export"], registry=ExtensionRegistry())
        with pytest.raises(ExtensionLoadError, match="extension id 'duplicate'.*one"):
            load_extensions(["one", "two"], registry=ExtensionRegistry())
    finally:
        _remove_modules("missing_export")
        _remove_modules("one")
        _remove_modules("two")


def test_extension_loader_rejects_unsupported_api_and_bad_content_root(tmp_path: Path, monkeypatch):
    (tmp_path / "future_extension.py").write_text(
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "extension = AgentFlowExtension(id='future', version='1.0.0', api_version=99, register=lambda: None)\n",
        encoding="utf-8",
    )
    (tmp_path / "missing_content.py").write_text(
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "from pathlib import Path\n"
        "extension = AgentFlowExtension(\n"
        "    id='missing',\n"
        "    version='1.0.0',\n"
        f"    content_root=Path({str(tmp_path / 'absent')!r}),\n"
        ")\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    try:
        with pytest.raises(ExtensionLoadError, match="supports api_version=2"):
            load_extensions(["future_extension"], registry=ExtensionRegistry())
        with pytest.raises(ExtensionLoadError, match="content_root does not exist"):
            load_extensions(["missing_content"], registry=ExtensionRegistry())
    finally:
        _remove_modules("future_extension")
        _remove_modules("missing_content")


def test_extension_registration_failure_is_fatal_and_redacted(tmp_path: Path, monkeypatch):
    (tmp_path / "broken_registration.py").write_text(
        "from agentflow_core.extensions import AgentFlowExtension\n"
        "def register():\n"
        "    raise RuntimeError('Authorization: Bearer customer-secret-token')\n"
        "extension = AgentFlowExtension(id='broken', version='1.0.0', register=register)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    registry = ExtensionRegistry()
    try:
        for _ in range(2):
            with pytest.raises(ExtensionLoadError) as exc_info:
                load_extensions(["broken_registration"], registry=registry)
            assert "broken" in str(exc_info.value)
            assert "customer-secret-token" not in str(exc_info.value)
        with pytest.raises(ExtensionLoadError, match="broken"):
            registry.content_roots()
    finally:
        _remove_modules("broken_registration")


def test_extension_readiness_failure_is_redacted():
    def fail_readiness() -> None:
        raise RuntimeError("Authorization: Bearer customer-secret-token")

    register_readiness_check("customer.credentials", fail_readiness)

    with pytest.raises(ExtensionReadinessError) as exc_info:
        load_configured_extensions(
            module_names=[],
            provider_selection=PluginProviderSelection(),
            registry=ExtensionRegistry(),
            provider_registry=PluginRegistry(),
        )

    assert "customer.credentials" in str(exc_info.value)
    assert "customer-secret-token" not in str(exc_info.value)


def test_extension_default_registration_is_idempotent():
    register_agent_tool_defaults("CustomerAgent", {"customer_lookup"})
    register_agent_tool_defaults("CustomerAgent", {"customer_lookup"})

    assert extension_contribution_registry.agent_tool_defaults() == {"CustomerAgent": frozenset({"customer_lookup"})}


def test_extension_api_router_registration_is_idempotent():
    from fastapi import APIRouter

    router = APIRouter()
    router.add_api_route("/customer", lambda: {"ok": True}, methods=["GET"])

    register_api_router("customer.v1", router, mount=ExtensionApiRouterMount.API_V1)
    register_api_router("customer.v1", router, mount=ExtensionApiRouterMount.API_V1)

    assert extension_contribution_registry.api_routers()[0].router is router


@pytest.mark.asyncio
async def test_extension_client_override_applies_after_builtin_registration() -> None:
    built_in = _NamedClientSingleton("built-in")
    extension = _NamedClientSingleton("extension")

    register_client("customer_runtime", extension)
    register_client("customer_runtime", extension)
    base_client_module.register_client("customer_runtime", built_in, replace=True)

    assert await get_client("customer_runtime") == "built-in"
    assert extension_contribution_registry.client_overrides() == {"customer_runtime": extension}

    extension_contribution_registry.apply_client_overrides()

    assert await get_client("customer_runtime") == "extension"


def test_extension_client_override_rejects_invalid_or_duplicate_ownership() -> None:
    register_client("customer_runtime", _NamedClientSingleton("first"))

    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_client("customer_runtime", _NamedClientSingleton("second"))
    with pytest.raises(ExtensionContributionError, match="client_name"):
        register_client("Customer Runtime", _NamedClientSingleton("invalid"))
    with pytest.raises(ExtensionContributionError, match="BaseClientSingleton"):
        register_client("other_runtime", object())  # type: ignore[arg-type]


def test_extension_platform_model_policy_replaces_platform_ids_without_removing_byo_support() -> None:
    direct_model_id = "bedrock/anthropic.claude-sonnet-5-5"
    profile_model_id = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    profile_spec = ModelSpec(
        name="Bedrock Claude Haiku 4.5",
        context_window=200_000,
        provider="bedrock",
        description="US cross-region inference profile",
        max_tokens=64_000,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=frozenset(),
        released_at="2025-10-15",
    )

    register_platform_model_policy(
        "customer-bedrock",
        model_specs={profile_model_id: profile_spec},
        platform_model_replacements={direct_model_id: profile_model_id},
    )

    assert direct_model_id in get_supported_model_ids()
    assert is_supported_model(direct_model_id)
    assert profile_model_id in get_supported_model_ids()
    assert get_model_spec(profile_model_id) == profile_spec
    assert direct_model_id not in get_model_catalog_ids(agent_invocable=True)
    assert profile_model_id in get_model_catalog_ids(agent_invocable=True)
    assert direct_model_id not in get_default_enabled_model_ids()
    assert profile_model_id in get_default_enabled_model_ids()

    class _ExtensionModelRequest(BaseModel):
        model: SupportedModelId

    assert _ExtensionModelRequest(model=profile_model_id).model == profile_model_id
    assert profile_model_id in _ExtensionModelRequest.model_json_schema()["properties"]["model"]["enum"]


def _priced_extension_spec(
    *,
    input_rate: str = "0.003",
    context_window: int = 200_000,
    max_tokens: int = 64_000,
) -> ModelSpec:
    return ModelSpec(
        name="Customer priced profile",
        context_window=context_window,
        provider="bedrock",
        cost_per_1k_tokens={
            "input": Decimal(input_rate),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=max_tokens,
        supports_tools=True,
        supports_prompt_caching=True,
        supported_prompt_cache_ttls=frozenset({"5m", "1h"}),
        supported_sampling_params=frozenset(),
        released_at="2026-01-01",
    )


def _pricing_source(*, effective_at: datetime | None = None) -> ExtensionModelPricingSource:
    return ExtensionModelPricingSource(
        source_artifact="fabrikam/model_policy.py@pricing-2026-08-01",
        effective_at=effective_at or datetime(2026, 8, 1, tzinfo=UTC),
        source_version="fabrikam-bedrock-2026-08-01",
    )


def test_resource_readers_follow_registration_and_restoration() -> None:
    saved = extension_contribution_registry.snapshot()
    private = ExtensionContributionRegistry()
    private.register_resource_policy("skill", "isolated", default_agents=("MainAgent",))
    private.register_streaming_tags("isolated.ui", buffered_tags=("isolated_card",))
    private.register_catalog_exposure_policy("isolated", hidden_tools=("isolated_tool",))
    assert contributed_resources.resource_policy("skill", "isolated") is None
    assert "isolated_tool" not in contributed_resources.hidden_catalog_tool_names()
    before = contributed_resources.streaming_tags()
    try:
        extension_contribution_registry.restore(private.snapshot())
        assert contributed_resources.resource_policy("skill", "isolated") == private.resource_policy(
            "skill", "isolated"
        )
        assert contributed_resources.streaming_tags() == private.streaming_tags()
        assert contributed_resources.hidden_catalog_tool_names() == frozenset({"isolated_tool"})
        register_resource_policy("artifact_type", "second", default_agents=("MainAgent",))
        assert contributed_resources.resource_policy("artifact_type", "second") is not None
    finally:
        extension_contribution_registry.restore(saved)
    assert contributed_resources.resource_policy("skill", "isolated") is None
    assert contributed_resources.resource_policy("artifact_type", "second") is None
    assert contributed_resources.streaming_tags() == before
    assert "isolated_tool" not in contributed_resources.hidden_catalog_tool_names()


def test_model_readers_follow_shared_registry_restore_and_ignore_private_registries() -> None:
    model_id = "bedrock/us.customer-isolated"
    policy = {model_id: _priced_extension_spec()}
    saved = extension_contribution_registry.snapshot()
    private = ExtensionContributionRegistry()
    private.register_platform_model_policy(
        "isolated",
        model_specs=policy,
        platform_model_replacements={},
        production_model_pricing={model_id: _pricing_source()},
    )
    assert private.platform_model_spec(model_id) == policy[model_id]
    assert model_id not in get_model_catalog_ids(agent_invocable=False)
    assert get_extension_model_pricing_provenance(model_id) is None

    extension_contribution_registry.restore(private.snapshot())
    assert get_model_spec(model_id) == policy[model_id]
    assert get_extension_model_pricing_provenance(model_id) is not None
    assert get_extension_model_pricing_provenance(model_id) == private.production_model_pricing_for_model(model_id)
    extension_contribution_registry.restore(saved)
    assert model_id not in get_model_catalog_ids(agent_invocable=False)
    assert get_extension_model_pricing_provenance(model_id) is None


def test_extension_model_pricing_is_default_deny() -> None:
    unpriced_model_id = "bedrock/us.customer-unpriced"
    priced_model_id = "bedrock/us.customer-priced"
    register_platform_model_policy(
        "customer-bedrock",
        model_specs={
            unpriced_model_id: _priced_extension_spec(),
            priced_model_id: _priced_extension_spec(),
        },
        platform_model_replacements={},
        production_model_pricing={priced_model_id: _pricing_source()},
    )

    assert get_extension_model_pricing_provenance(unpriced_model_id) is None
    assert get_extension_model_pricing_provenance("openai/gpt-5.4-mini") is None

    provenance = get_extension_model_pricing_provenance(priced_model_id)
    assert provenance is not None
    assert provenance.policy_id == "customer-bedrock"
    assert provenance.model_id == priced_model_id
    assert provenance.source_artifact == "fabrikam/model_policy.py@pricing-2026-08-01"
    assert provenance.effective_at == datetime(2026, 8, 1, tzinfo=UTC)
    assert provenance.source_version == "fabrikam-bedrock-2026-08-01"
    assert len(provenance.content_digest) == 64


def test_extension_model_pricing_digest_is_canonical_and_load_order_independent() -> None:
    model_id = "bedrock/us.customer-priced"
    register_platform_model_policy(
        "z-unrelated",
        model_specs={"bedrock/us.unrelated": _priced_extension_spec()},
        platform_model_replacements={},
    )
    register_platform_model_policy(
        "customer-bedrock",
        model_specs={model_id: _priced_extension_spec()},
        platform_model_replacements={},
        production_model_pricing={
            model_id: _pricing_source(effective_at=datetime(2026, 7, 31, 20, tzinfo=timezone(timedelta(hours=-4))))
        },
    )
    first = get_extension_model_pricing_provenance(model_id)
    assert first is not None

    extension_contribution_registry.restore(
        replace(
            extension_contribution_registry.snapshot(),
            platform_model_policies={},
        )
    )
    register_platform_model_policy(
        "customer-bedrock",
        model_specs={model_id: _priced_extension_spec(input_rate="0.0030")},
        platform_model_replacements={},
        production_model_pricing={model_id: _pricing_source()},
    )
    register_platform_model_policy(
        "a-unrelated",
        model_specs={"bedrock/us.unrelated": _priced_extension_spec()},
        platform_model_replacements={},
    )
    second = get_extension_model_pricing_provenance(model_id)

    assert second is not None
    assert second.content_digest == first.content_digest
    assert second.effective_at == first.effective_at == datetime(2026, 8, 1, tzinfo=UTC)


def test_extension_model_pricing_digest_changes_with_material_source_facts() -> None:
    model_id = "bedrock/us.customer-priced"

    def digest(
        *,
        input_rate: str = "0.003",
        context_window: int = 200_000,
        max_tokens: int = 64_000,
        effective_at: datetime | None = None,
    ) -> str:
        extension_contribution_registry.restore(
            replace(extension_contribution_registry.snapshot(), platform_model_policies={})
        )
        register_platform_model_policy(
            "customer-bedrock",
            model_specs={
                model_id: _priced_extension_spec(
                    input_rate=input_rate,
                    context_window=context_window,
                    max_tokens=max_tokens,
                )
            },
            platform_model_replacements={},
            production_model_pricing={model_id: _pricing_source(effective_at=effective_at)},
        )
        provenance = get_extension_model_pricing_provenance(model_id)
        assert provenance is not None
        return provenance.content_digest

    baseline = digest()
    assert digest(input_rate="0.004") != baseline
    assert digest(context_window=300_000) != baseline
    assert digest(max_tokens=32_000) != baseline
    assert digest(effective_at=datetime(2026, 8, 2, tzinfo=UTC)) != baseline


def test_extension_model_pricing_rejects_conflicting_provenance_for_one_policy() -> None:
    model_id = "bedrock/us.customer-priced"
    register_platform_model_policy(
        "customer-bedrock",
        model_specs={model_id: _priced_extension_spec()},
        platform_model_replacements={},
        production_model_pricing={model_id: _pricing_source()},
    )

    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_platform_model_policy(
            "customer-bedrock",
            model_specs={model_id: _priced_extension_spec()},
            platform_model_replacements={},
            production_model_pricing={
                model_id: ExtensionModelPricingSource(
                    source_artifact="fabrikam/model_policy.py@other-release",
                    effective_at=datetime(2026, 8, 1, tzinfo=UTC),
                    source_version="other-release",
                )
            },
        )


@pytest.mark.parametrize(
    ("model_specs", "production_model_pricing", "message"),
    [
        ({}, {"bedrock/us.customer-priced": _pricing_source()}, "must be owned by the same policy"),
        (
            {"bedrock/us.customer-priced": _priced_extension_spec()},
            {"bedrock/us.customer-priced": _pricing_source(effective_at=datetime(2026, 8, 1))},
            "timezone-aware",
        ),
    ],
)
def test_extension_model_pricing_rejects_invalid_authorization(model_specs, production_model_pricing, message) -> None:
    with pytest.raises(ExtensionContributionError, match=message):
        register_platform_model_policy(
            "customer-bedrock",
            model_specs=model_specs,
            platform_model_replacements={},
            production_model_pricing=production_model_pricing,
        )


@pytest.mark.parametrize("missing_bucket", ["cached", "cache_write"])
def test_extension_model_pricing_requires_every_dispatch_rate_bucket(missing_bucket: str) -> None:
    model_id = "bedrock/us.customer-priced"
    spec = _priced_extension_spec()
    assert spec.cost_per_1k_tokens is not None
    incomplete_rates = dict(spec.cost_per_1k_tokens)
    incomplete_rates[missing_bucket] = None

    with pytest.raises(ExtensionContributionError, match="non-null input/output/cached/cache_write"):
        register_platform_model_policy(
            "customer-bedrock",
            model_specs={model_id: replace(spec, cost_per_1k_tokens=incomplete_rates)},
            platform_model_replacements={},
            production_model_pricing={model_id: _pricing_source()},
        )


@pytest.mark.asyncio
async def test_extension_embedding_model_registration_updates_runtime_eligibility() -> None:
    embedding_model_id = "bedrock/us.vendor.embed-v1:0"
    embedding_spec = ModelSpec(
        name="Vendor Embed v1",
        context_window=128_000,
        provider="bedrock",
        description="Extension-owned embedding inference profile",
        released_at="2026-01-01",
    )

    curated_ids = get_supported_embedding_model_ids()
    assert embedding_model_id not in curated_ids

    register_platform_model_policy(
        "customer-embeddings",
        model_specs={embedding_model_id: embedding_spec},
        platform_model_replacements={},
    )

    assert get_model_category(embedding_model_id) == "embedding"
    assert get_supported_embedding_model_ids()[: len(curated_ids)] == curated_ids
    assert embedding_model_id in get_supported_embedding_model_ids()
    assert embedding_model_id in get_supported_byo_model_ids()
    assert TenantLLMService._validate_enabled_embedding_model_ids([embedding_model_id]) == [embedding_model_id]

    resolved = await TenantLLMService().resolve_model(
        "tenant-a",
        embedding_model_id,
        effective_policy=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
            enabled_embedding_models=frozenset({embedding_model_id}),
        ),
    )

    assert resolved.model == embedding_model_id


def test_extension_platform_model_policy_rejects_duplicate_ownership_after_composition() -> None:
    direct_model_id = "bedrock/anthropic.claude-sonnet-5-5"
    profile_model_id = "bedrock/us.customer-profile"
    profile_spec = ModelSpec(
        name="Customer profile",
        context_window=200_000,
        provider="bedrock",
        supports_tools=True,
        supported_sampling_params=frozenset(),
        released_at="2026-01-01",
    )

    register_platform_model_policy(
        "customer-bedrock",
        model_specs={profile_model_id: profile_spec},
        platform_model_replacements={direct_model_id: profile_model_id},
    )
    register_platform_model_policy(
        "other-customer-bedrock",
        model_specs={"bedrock/us.other-profile": profile_spec},
        platform_model_replacements={direct_model_id: "bedrock/us.other-profile"},
    )
    with pytest.raises(ExtensionContributionError, match="replacement sources already have an owner"):
        extension_contribution_registry.validate_platform_model_policies()


def test_extension_platform_model_policy_rejects_duplicate_spec_ownership_after_composition() -> None:
    profile_model_id = "bedrock/us.customer-profile"
    profile_spec = _priced_extension_spec()

    for policy_id in ("first-customer", "second-customer"):
        register_platform_model_policy(
            policy_id,
            model_specs={profile_model_id: profile_spec},
            platform_model_replacements={},
            production_model_pricing={profile_model_id: _pricing_source()},
        )

    with pytest.raises(ExtensionContributionError, match="model specs already have an owner"):
        extension_contribution_registry.validate_platform_model_policies()


def test_extension_platform_model_policy_rejects_invalid_targets_after_composition() -> None:
    direct_model_id = "bedrock/anthropic.claude-sonnet-5-5"
    profile_model_id = "bedrock/us.customer-profile"
    register_platform_model_policy(
        "customer-bedrock",
        model_specs={
            profile_model_id: ModelSpec(
                name="Customer profile",
                context_window=200_000,
                provider="bedrock",
                max_tokens=64_000,
                supports_tools=False,
                supported_sampling_params=frozenset(),
                released_at="2026-01-01",
            )
        },
        platform_model_replacements={direct_model_id: profile_model_id},
    )

    with pytest.raises(ExtensionContributionError, match="tool-capable chat models"):
        extension_contribution_registry.validate_platform_model_policies()


@pytest.mark.parametrize(
    "module_names",
    [
        ["replacement_policy_extension", "model_spec_extension"],
        ["model_spec_extension", "replacement_policy_extension"],
    ],
)
def test_extension_model_policy_validation_uses_the_completed_union_in_any_load_order(module_names) -> None:
    direct_model_id = "bedrock/anthropic.claude-sonnet-5-5"
    profile_model_id = "bedrock/us.customer-profile"
    profile_spec = ModelSpec(
        name="Customer profile",
        context_window=200_000,
        provider="bedrock",
        max_tokens=64_000,
        supports_tools=True,
        supported_sampling_params=frozenset(),
        released_at="2026-01-01",
    )

    replacement_module = ModuleType("replacement_policy_extension")
    replacement_module.extension = AgentFlowExtension(
        id="replacement-policy",
        version="1.0.0",
        register=lambda: register_platform_model_policy(
            "replacement-policy",
            model_specs={},
            platform_model_replacements={direct_model_id: profile_model_id},
        ),
    )
    model_module = ModuleType("model_spec_extension")
    model_module.extension = AgentFlowExtension(
        id="model-spec",
        version="1.0.0",
        register=lambda: register_platform_model_policy(
            "model-spec",
            model_specs={profile_model_id: profile_spec},
            platform_model_replacements={},
        ),
    )
    sys.modules[replacement_module.__name__] = replacement_module
    sys.modules[model_module.__name__] = model_module
    try:
        result = load_extensions(module_names, registry=ExtensionRegistry())
    finally:
        _remove_modules(replacement_module.__name__)
        _remove_modules(model_module.__name__)

    assert [loaded.descriptor.id for loaded in result.loaded_extensions] == [
        "replacement-policy" if name == replacement_module.__name__ else "model-spec" for name in module_names
    ]
    assert extension_contribution_registry.platform_model_replacements() == {direct_model_id: profile_model_id}
    assert extension_contribution_registry.platform_model_specs() == {profile_model_id: profile_spec}


def test_extension_model_policy_validation_rejects_targets_missing_from_the_completed_union() -> None:
    registry = ExtensionRegistry()
    direct_model_id = "bedrock/anthropic.claude-sonnet-5-5"
    profile_model_id = "bedrock/us.customer-profile"
    module = ModuleType("missing_model_target_extension")
    module.extension = AgentFlowExtension(
        id="missing-model-target",
        version="1.0.0",
        register=lambda: register_platform_model_policy(
            "missing-model-target",
            model_specs={},
            platform_model_replacements={direct_model_id: profile_model_id},
        ),
    )
    sys.modules[module.__name__] = module
    try:
        with pytest.raises(ExtensionLoadError, match="unknown_targets") as exc_info:
            load_extensions([module.__name__], registry=registry)
    finally:
        _remove_modules(module.__name__)

    assert isinstance(exc_info.value.__cause__, ExtensionContributionError)


def test_extension_api_router_rejects_implicit_or_malformed_registration() -> None:
    from fastapi import APIRouter

    router = APIRouter()
    with pytest.raises(ExtensionContributionError, match="router_id"):
        register_api_router("Customer API", router, mount=ExtensionApiRouterMount.API_V1)
    with pytest.raises(ExtensionContributionError, match="mount must be ExtensionApiRouterMount"):
        register_api_router("customer.api", router, mount="api_v1")  # type: ignore[arg-type]
    with pytest.raises(ExtensionContributionError, match="fastapi.APIRouter"):
        register_api_router("customer.api", object(), mount=ExtensionApiRouterMount.API_V1)  # type: ignore[arg-type]


def test_extension_agent_artifact_defaults_are_typed_and_idempotent():
    register_agent_artifact_defaults("CustomerAgent", ["warehouse_query_result"])
    register_agent_artifact_defaults("CustomerAgent", ["warehouse_query_result"])

    assert extension_contribution_registry.agent_artifact_defaults() == {
        "CustomerAgent": frozenset({"warehouse_query_result"})
    }


def test_extension_streaming_tags_are_typed_owned_and_idempotent():
    register_streaming_tags(
        "customer.ui",
        buffered_tags=("customer_card",),
        unbuffered_tags=("customer_feed",),
    )
    register_streaming_tags(
        "customer.ui",
        buffered_tags=("customer_card",),
        unbuffered_tags=("customer_feed",),
    )

    contributions = [
        contribution
        for contribution in extension_contribution_registry.streaming_tags()
        if contribution.owner_id == "customer.ui"
    ]
    assert len(contributions) == 1
    contribution = contributions[0]
    assert contribution.owner_id == "customer.ui"
    assert contribution.buffered_tags == frozenset({"customer_card"})
    assert contribution.unbuffered_tags == frozenset({"customer_feed"})
    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_streaming_tags("customer.ui", buffered_tags=("other_card",))
    with pytest.raises(ExtensionContributionError, match="already have an owner"):
        register_streaming_tags("other.ui", buffered_tags=("customer_card",))


def test_extension_streaming_tags_reject_reserved_tags():
    register_streaming_tags("customer.ui", buffered_tags=("customer_card",))

    with pytest.raises(ExtensionContributionError, match="reserved tags"):
        extension_contribution_registry.validate_streaming_tags(reserved_tags={"customer_card"})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"buffered_tags": ("customer_card", "customer_card")},
        {"buffered_tags": ("customer_card",), "unbuffered_tags": ("customer_card",)},
        {"buffered_tags": ("CustomerCard",)},
        {},
    ],
)
def test_extension_streaming_tags_reject_invalid_contracts(kwargs):
    with pytest.raises(ExtensionContributionError):
        register_streaming_tags("customer.ui", **kwargs)


@pytest.mark.parametrize("artifact_names", [[], ["Bad Artifact"], ["report", "report"]])
def test_extension_agent_artifact_defaults_reject_invalid_values(artifact_names: list[str]):
    with pytest.raises(ExtensionContributionError):
        register_agent_artifact_defaults("CustomerAgent", artifact_names)


def test_extension_agent_artifact_defaults_reject_unknown_resources():
    register_agent_artifact_defaults("CustomerAgent", ["missing_artifact"])

    with pytest.raises(ExtensionContributionError, match="unknown_artifacts_by_agent"):
        extension_contribution_registry.validate_agent_artifact_defaults(
            registered_agent_names={"CustomerAgent"},
            registered_artifact_names={"report"},
        )


def test_tool_runtime_policy_union_validation_and_rollback():
    from agentflow_core.extensions import register_tool_runtime_policy

    registry = extension_contribution_registry
    snapshot = registry.snapshot()
    try:
        register_tool_runtime_policy("test.runtime-one", disabled_tools={"future_tool"})
        register_tool_runtime_policy("test.runtime-one", disabled_tools={"future_tool"})
        register_tool_runtime_policy("test.runtime-two", disabled_tools={"another_tool"})
        assert not registry.is_tool_runtime_enabled("future_tool")
        assert not registry.is_tool_runtime_enabled("another_tool")
        assert registry.is_tool_runtime_enabled("ordinary_tool")
        assert is_tool_exposed_in_catalog("future_tool")
        with pytest.raises(ExtensionContributionError, match="already registered"):
            register_tool_runtime_policy("test.runtime-one", disabled_tools={"different_tool"})
        for names in ("one_tool", [], ["BAD"], ["same", "same"]):
            with pytest.raises(ExtensionContributionError):
                register_tool_runtime_policy("test.invalid", disabled_tools=names)
    finally:
        registry.restore(snapshot)
    assert registry.is_tool_runtime_enabled("future_tool")
    assert registry.is_tool_runtime_enabled("another_tool")


def test_resource_policy_retargets_defaults_without_changing_core_content():
    from agentflow_core.agents.new_agent_template import (
        default_artifact_ids_for_new_agents,
        default_skill_ids_for_new_agents,
    )
    from agentflow_core.artifacts.defaults import artifact_id_for, load_artifact_defaults
    from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
    from agentflow_core.skills.defaults import load_skill_defaults, skill_id_for
    from tests.fixtures.principals import authenticated_principal_fixture

    assert skill_id_for("skill-authoring") not in default_skill_ids_for_new_agents()
    assert artifact_id_for("draft_skill") not in default_artifact_ids_for_new_agents()
    baseline = extension_contribution_registry.snapshot()
    register_resource_policy(
        "skill", "skill-authoring", default_agents=("ResearchAgent",), admin_only=True, default_for_new_agent=True
    )
    register_resource_policy(
        "artifact_type", "draft_skill", default_agents=("ResearchAgent",), admin_only=True, default_for_new_agent=True
    )
    principal = authenticated_principal_fixture(
        user_id="auth0|customer", tenant_name="tenant", token_use="runtime_session", token_scopes=("agentflow:*",)
    )
    assert next(s for s in load_skill_defaults() if s.name == "skill-authoring").default_agents == ("ResearchAgent",)
    assert next(a for a in load_artifact_defaults() if a.name == "draft_skill").default_agents == ["ResearchAgent"]
    assert not runtime_resource_is_enabled(principal, resource_type="skill", resource_name="skill-authoring")
    assert not runtime_resource_is_enabled(principal, resource_type="artifact_type", resource_name="draft_skill")
    assert skill_id_for("skill-authoring") in default_skill_ids_for_new_agents()
    assert artifact_id_for("draft_skill") in default_artifact_ids_for_new_agents()
    extension_contribution_registry.restore(baseline)
    assert next(s for s in load_skill_defaults() if s.name == "skill-authoring").default_agents == (
        "ResourceAuthorAgent",
    )
    assert next(a for a in load_artifact_defaults() if a.name == "draft_skill").default_agents == [
        "ResourceAuthorAgent"
    ]
    assert runtime_resource_is_enabled(principal, resource_type="skill", resource_name="skill-authoring")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resource_type": "tools"},
        {"resource_name": " skill-authoring"},
        {"default_agents": "MainAgent"},
        {"default_agents": (" MainAgent",)},
        {"excluded_agents": ("MainAgent",)},
        {"admin_only": "true"},
        {"default_for_new_agent": "true"},
    ],
)
def test_resource_policy_rejects_invalid_contracts(kwargs):
    arguments = {"resource_type": "skill", "resource_name": "skill-authoring", "default_agents": ("MainAgent",)}
    with pytest.raises(ExtensionContributionError):
        register_resource_policy(**(arguments | kwargs))


def test_resource_policy_rejects_conflicting_owners():
    register_resource_policy("skill", "skill-authoring", default_agents=("MainAgent",))
    register_resource_policy("skill", "skill-authoring", default_agents=("MainAgent",))
    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_resource_policy("skill", "skill-authoring", default_agents=("ResearchAgent",))


def test_directory_with_request_only_levels_registers_without_logging_exception_text(caplog) -> None:
    class Directory:
        @property
        def levels(self):
            raise RuntimeError("private client details")

        async def list_scope_options(
            self, *, principal: AuthPrincipal, parent: ScopeRef | None = None
        ) -> list[ScopeOption]:
            return []

    directory = Directory()
    logger = get_logger().logger
    logger.addHandler(caplog.handler)
    try:
        register_scope_directory_provider("lazy", directory)
    finally:
        logger.removeHandler(caplog.handler)
    assert plugin_registry.get_scope_directory_provider("lazy") is directory
    assert "RuntimeError" in caplog.text
    assert "private client details" not in caplog.text


@pytest.mark.parametrize(
    ("levels", "error"),
    [
        (ScopeLevel("a", "A"), "use a list or tuple"),
        ((ScopeLevel("a", "A", parent="b"),), "missing parent 'b'"),
        ((ScopeLevel("a", "A"), ScopeLevel("a", "Other")), "duplicate id 'a'"),
        ((ScopeLevel("a", "A", parent="b"), ScopeLevel("b", "B", parent="a")), "parent cycle at 'a'"),
        ((ScopeLevel("a", "A", can_enter=1),), "can_enter must be a boolean or None"),
        ((ScopeLevel("a", " "),), "expected nonblank id and label"),
    ],
)
def test_invalid_scope_levels_stop_extension_loading(monkeypatch, levels, error) -> None:
    class Directory:
        scope_levels = levels

        async def list_scope_options(
            self, *, principal: AuthPrincipal, parent: ScopeRef | None = None
        ) -> list[ScopeOption]:
            return []

    module = ModuleType("places_extension")
    module.extension = AgentFlowExtension(
        id="places", version="1.0.0", register=lambda: register_scope_directory_provider("directory", Directory())
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with pytest.raises(ExtensionLoadError) as exc:
        load_extensions([module.__name__], registry=ExtensionRegistry())
    assert "Failed to register AgentFlow extension 'places'" in str(exc.value)
    assert f"level 'a': {error}" in str(exc.value)


@pytest.mark.parametrize("name", ["budget", "duplicate"])
def test_settings_conflict_identifies_the_registering_extension(name, monkeypatch):
    def register():
        section = SettingsSection(name, "Title", (SettingsField("value", "Value", "text"),))
        register_settings_section(section)
        if name == "duplicate":
            register_settings_section(section)

    module = ModuleType("settings_demo")
    module.extension = AgentFlowExtension(id="settings-demo", version="1.0.0", register=register)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with pytest.raises(ExtensionLoadError, match=f"settings-demo.*{name}.*already has an owner"):
        load_extensions([module.__name__], registry=ExtensionRegistry())


@pytest.mark.asyncio
async def test_settings_require_bound_tenant_even_with_configured_default(monkeypatch):
    from agentflow_core.database.connection import CURRENT_TENANT

    monkeypatch.setenv("TENANT", "configured")
    token = CURRENT_TENANT.set(None)
    try:
        with pytest.raises(RuntimeError, match="bound tenant"):
            await read_settings(SettingsSection("demo", "Title", (SettingsField("value", "Value", "text"),)))
    finally:
        CURRENT_TENANT.reset(token)


def test_extension_tenant_names_are_exact() -> None:
    assert require_tenant_name("a-b_2") == "a-b_2"
    for invalid in ("Tenant", " tenant", "tenant ", "a.b", "a" * 64):
        with pytest.raises(ValueError, match="Invalid tenant name"):
            require_tenant_name(invalid)


@pytest.mark.parametrize(
    ("installed", "project_name", "requirement", "warning"),
    [
        ("0.17.0", "agentflow-backend", ">=0.17", None),
        ("0.17.0.dev1", "agentflow-backend", ">=0.17", "running Core 0.17.0.dev1"),
        ("0.18.0rc1", "agentflow-backend", ">=0.17", None),
        ("0.16.9", "agentflow-backend", ">=0.17", "running Core 0.16.9"),
        (None, "agentflow-backend", ">=0.18", None),
        (None, "agentflow-backend", ">=0.19", "running Core 0.18.0"),
        (None, "another-project", ">=0.18", "installed version unknown"),
    ],
)
def test_core_range_is_advisory(monkeypatch, caplog, tmp_path, installed, project_name, requirement, warning):
    def metadata_version(name):
        if installed is None:
            raise PackageNotFoundError(name)
        return installed

    source = tmp_path / "pyproject.toml"
    source.write_text(f'[project]\nname = "{project_name}"\nversion = "0.18.0"\n')
    project_file = Path(__file__).resolve().parents[3] / "pyproject.toml"
    open_path = Path.open

    def open_source(path, *args, **kwargs):
        return open_path(source if path == project_file else path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_source)
    monkeypatch.setattr("agentflow_core.installation.loader.version", metadata_version)
    registered = []
    module = ModuleType("range_extension")
    module.extension = AgentFlowExtension(
        id="demo", version="1.0.0", register=lambda: registered.append("demo"), requires_core=requirement
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    load_extensions([module.__name__], registry=ExtensionRegistry())
    assert registered == ["demo"]
    warnings = [
        r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "requires Core" in r.getMessage()
    ]
    assert warnings == ([f"Extension demo requires Core {requirement}, {warning}"] if warning else [])


def test_provider_advice_follows_selection_per_extension(monkeypatch):
    from agentflow_core.plugins.defaults import (
        EmptyScopeDirectoryProvider,
        NoopAuthProvider,
        NoopScopeResolver,
        NoopTenantMappingProvider,
    )

    providers = PluginRegistry()
    registry = ExtensionRegistry()
    module = ModuleType("provider_advice")

    class Directory(EmptyScopeDirectoryProvider):
        scope_levels = (ScopeLevel("place", "Place"),)

    class MachineAuthProvider(NoopAuthProvider):
        def supports(self, *, token, unverified_claims):
            return False

    def register():
        providers.register_provider("admin_auth", "staff", NoopAuthProvider())
        providers.register_provider("admin_auth", "backup", NoopAuthProvider())
        providers.register_provider("machine_auth", "services", MachineAuthProvider())
        providers.register_provider("runtime_auth", "chat", NoopAuthProvider())
        providers.register_provider("scope_directory", "places", Directory())
        providers.register_provider("scope_resolver", "paths", NoopScopeResolver())
        providers.register_provider("tenant_mapping", "tenants", NoopTenantMappingProvider())

    module.extension = AgentFlowExtension(id="providers", version="1.0.0", register=register)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def compose(selection):
        return load_configured_extensions(
            module_names=[module.__name__], provider_selection=selection, registry=registry, provider_registry=providers
        )

    inactive = compose(PluginProviderSelection())
    active = compose(
        PluginProviderSelection(
            admin_auth_provider="backup",
            machine_auth_provider="services",
            runtime_auth_provider="chat",
            scope_directory_provider="places",
            scope_resolver_provider="paths",
            tenant_mapping_provider="tenants",
        )
    )
    assert "Warning:" not in next(active.summaries())[0]
    summary, unused = next(inactive.summaries())
    assert not unused
    assert [line.split("Set ")[1].split()[0] for line in summary.splitlines() if "Warning:" in line] == [
        "AGENTFLOW_ADMIN_AUTH_PROVIDER=backup",
        "AGENTFLOW_ADMIN_AUTH_PROVIDER=staff",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER=services",
        "AGENTFLOW_RUNTIME_AUTH_PROVIDER=chat",
        "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER=places",
        "AGENTFLOW_SCOPE_RESOLVER_PROVIDER=paths",
        "AGENTFLOW_TENANT_MAPPING_PROVIDER=tenants",
    ]
