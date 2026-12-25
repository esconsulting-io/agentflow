"""The model operations used by dispatch, retrieval, guardrails and background jobs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Literal, Protocol

from agentflow_core.utils.startup_slot import StartupSlot

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.database.migration_models import LLMConfigurationModel
    from agentflow_core.identity.principal import AuthenticatedPrincipal
    from agentflow_core.llm.helper_models import AgentFlowLLMHelper
    from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
    from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
    from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
    from agentflow_core.llm.tenant_resolution import ResolvedTenantModel


class TenantModelResolver(Protocol):
    async def _lock_model_policy_state_in_session(self, session: AsyncSession) -> object: ...

    async def validate_agent_model_selection_in_session(self, session: AsyncSession, model: str | None) -> None: ...

    async def get_model_policy(self, tenant_id: str, *, session: AsyncSession | None = None) -> TenantModelPolicy: ...

    async def get_model_configuration_snapshot(
        self,
        tenant_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[list[LLMConfigurationModel], TenantModelPolicy, dict[str, str | None]]: ...

    async def validate_explicit_embedding_model(self, tenant_id: str | None, model: str) -> None: ...

    async def resolve_model(
        self,
        tenant_id: str | None,
        model: str | None,
        *,
        task: str | None = None,
        principal: AuthenticatedPrincipal | None = None,
        allow_fallback: bool = True,
        require_vision: bool = False,
        require_tools: bool = False,
        require_json_object: bool = False,
        require_json_schema: bool = False,
        effective_policy: TenantModelPolicy | None = None,
    ) -> ResolvedTenantModel: ...

    async def resolve_helper_model(
        self,
        tenant_id: str,
        helper: AgentFlowLLMHelper,
        *,
        principal: AuthenticatedPrincipal | None = None,
    ) -> ResolvedTenantModel | None: ...

    async def get_bedrock_accessible_model_ids(
        self,
        tenant_id: str,
        *,
        model_ids: Sequence[str],
        credential_mode: Literal["platform", "byo"],
        resolved_credentials: ResolvedLiteLLMCredentials | None = None,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
        deadline_s: float = ...,
    ) -> frozenset[str]: ...

    async def resolve_litellm_credentials(
        self,
        tenant_id: str | None,
        model: str,
        *,
        credential_mode: Literal["active", "platform", "byo"] = "active",
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> ResolvedLiteLLMCredentials: ...


tenant_resolver_factory: StartupSlot[Callable[[], TenantModelResolver]] = StartupSlot(
    missing="Tenant model resolution is not configured"
)


def tenant_model_resolver() -> TenantModelResolver:
    return tenant_resolver_factory.get()()
