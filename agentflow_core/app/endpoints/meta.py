"""Cross-cutting listing endpoints: product features and available LLM models.

Mounted under ``/api/v1`` alongside every other customer-facing router so
clients can rely on a single consistent version prefix. Health probes
(``/``, ``/health``, ``/ready``) intentionally stay at the root — those
are infrastructure contracts (ALB target health, liveness) that don't
follow the versioning scheme.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.artifacts.html_safety import HTML_CANVAS_IMAGE_HOSTS
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_model_policy
from agentflow_core.goals.feature_policy import is_goal_feature_enabled
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import (
    MODEL_CAPABILITIES_CONTRACT_VERSION,
    ReasoningCapabilities,
    get_model_catalog_ids,
    get_model_provider,
    get_model_spec,
    public_rate_table,
    sampling_constraints_payload,
    serialize_rate_table,
    sort_model_ids_for_display,
    supports_vision,
)
from agentflow_core.llm.provider_model_access import ProviderModelAccess
from agentflow_core.llm.reasoning import (
    reasoning_capability_payload,
    supported_reasoning_efforts_payload,
)
from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from agentflow_core.llm.tenant_model_access import resolve_scope_provider_access
from agentflow_core.llm.tenant_resolution import get_available_chat_model_ids
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tenant_models.model_settings import resolve_model_access_availability
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService, get_tenant_llm_service

logger = get_logger()

router = APIRouter(tags=["meta"])


class GoalFeatures(BaseModel):
    enabled: bool


class HTMLCanvasFeatures(BaseModel):
    image_hosts: list[str]


class ProductFeatures(BaseModel):
    goals: GoalFeatures
    html_canvas: HTMLCanvasFeatures


@router.get(
    "/features",
    response_model=ProductFeatures,
    summary="Get product feature availability",
)
async def get_product_features(current_user: AuthenticatedPrincipal = Depends(get_current_user)) -> dict:
    return {
        "goals": {
            "enabled": is_goal_feature_enabled(current_user.tenant_name),
        },
        "html_canvas": {
            "image_hosts": list(HTML_CANVAS_IMAGE_HOSTS),
        },
    }


class ModelCatalogCapabilities(BaseModel):
    contextWindow: int | None
    supportsVision: bool
    supportsStreaming: bool
    supportsTools: bool | None
    supportsReasoning: bool
    reasoning: ReasoningCapabilities | None
    supportsTextVerbosity: bool
    supportsJsonObjectResponseFormat: bool
    supportsJsonSchemaResponseFormat: bool
    supportedSamplingParameters: list[str]
    samplingConstraints: dict[str, dict[str, str | bool | None]]


class CatalogModelResponse(BaseModel):
    id: str
    name: str
    provider: str
    description: str
    providerAccessible: bool | None
    providerAccessReason: str | None
    capabilities: ModelCatalogCapabilities
    capabilityContractVersion: int
    supportedReasoningEfforts: list[str] | None
    defaultReasoningEffort: str | None
    supportedTextVerbosity: list[str] | None
    available: bool
    availabilityReason: str | None
    pricingMode: str
    byoAllowed: bool
    assignedHelpers: list[str]
    costPer1kTokens: dict[str, float | None] | None = None
    costPer1kTokensExact: dict[str, str | None] | None = None
    maxTokens: int | None = None
    releasedAt: str


def _model_info_dict(
    model_str: str,
    *,
    assigned_helpers: list[str] | None = None,
    provider_access: ProviderModelAccess | None = None,
    require_provider_access: bool = False,
) -> dict | None:
    spec = get_model_spec(model_str)
    provider = get_model_provider(model_str, default="unknown")
    if not spec or "/" not in model_str:
        return None

    availability = resolve_model_access_availability(
        model_str,
        provider_access=provider_access,
        require_provider_access=require_provider_access,
    )
    model_name = spec.name
    reasoning = spec.reasoning
    supported_reasoning_efforts = supported_reasoning_efforts_payload(reasoning)
    model_info: dict = {
        "id": model_str,
        "name": model_name,
        "provider": provider,
        "description": spec.description or f"{model_name} model",
        # Raw probe verdict alongside the folded availability: null means the
        # probe reached no verdict. Execution-qualified callers fail closed on
        # that unknown state while broader configuration surfaces may retain it.
        "providerAccessible": provider_access.accessible if provider_access is not None else None,
        "providerAccessReason": provider_access.reason if provider_access is not None else None,
        "capabilities": {
            "contextWindow": spec.context_window,
            "supportsVision": supports_vision(model_str),
            "supportsStreaming": True,
            "supportsTools": spec.supports_tools,
            "supportsReasoning": reasoning is not None and reasoning.state in {"supported", "mandatory"},
            "reasoning": reasoning_capability_payload(reasoning),
            "supportsTextVerbosity": spec.supported_text_verbosity is not None,
            "supportsJsonObjectResponseFormat": spec.supports_json_object_response_format,
            "supportsJsonSchemaResponseFormat": spec.supports_json_schema_response_format,
            "supportedSamplingParameters": sorted(spec.supported_sampling_params),
            "samplingConstraints": sampling_constraints_payload(spec),
        },
        "capabilityContractVersion": MODEL_CAPABILITIES_CONTRACT_VERSION,
        "supportedReasoningEfforts": supported_reasoning_efforts,
        "defaultReasoningEffort": reasoning.default_effort if reasoning is not None else None,
        "supportedTextVerbosity": list(spec.supported_text_verbosity) if spec.supported_text_verbosity else None,
        # Access is independent of pricing. The catalog rates below are display
        # metadata; dispatch captures and validates its own financial evidence.
        "available": availability.available,
        "availabilityReason": availability.reason,
        "pricingMode": availability.pricing_mode,
        "byoAllowed": True,
        "assignedHelpers": assigned_helpers or [],
    }
    if spec.cost_per_1k_tokens is not None:
        model_info["costPer1kTokens"] = public_rate_table(spec.cost_per_1k_tokens)
        model_info["costPer1kTokensExact"] = serialize_rate_table(spec.cost_per_1k_tokens)
    if spec.max_tokens is not None:
        model_info["maxTokens"] = spec.max_tokens
    model_info["releasedAt"] = spec.released_at
    return model_info


def catalog_model_payloads() -> list[dict]:
    """Return the full AgentFlow chat catalog without tenant filtering or access probes."""
    available_models: list[dict] = []
    for model_str in sort_model_ids_for_display(get_model_catalog_ids(agent_invocable=True)):
        model_info = _model_info_dict(model_str)
        if model_info is not None:
            available_models.append(model_info)
    return available_models


async def tenant_model_payloads(principal: AuthenticatedPrincipal) -> list[dict]:
    """Return chat models enabled for this principal's tenant.

    Eval replay and the chat picker both use this set. The live LiteLLM catalog
    can contain models the tenant has not enabled; those IDs fail before any
    scenario runs.
    """
    tenant_service = get_tenant_llm_service()
    configs, tenant_policy, helper_models = await tenant_service.get_model_configuration_snapshot(principal.tenant_name)
    policy = merge_runtime_effective_model_policy(tenant_policy, principal)
    model_ids = sort_model_ids_for_display(get_available_chat_model_ids(policy))
    helpers_by_model: dict[str, list[str]] = {}
    for helper in AgentFlowLLMHelper:
        resolved = TenantLLMService.helper_model_for_policy(policy, helper_models, helper)
        if resolved is not None:
            helpers_by_model.setdefault(resolved.model, []).append(helper.value)

    # One probe per provider plus exact Bedrock target discovery, concurrently
    # and bounded so a slow provider cannot hold up the picker. This
    # execution-qualified surface fails closed when a supported provider cannot
    # establish positive access.
    access_by_model = await resolve_scope_provider_access(
        tenant_service,
        tenant_id=principal.tenant_name,
        model_ids=list(model_ids),
        credential_mode=policy.mode,
        provider_snapshot=TenantProviderConfigurationSnapshot(principal.tenant_name, tuple(configs)),
    )

    available_models: list[dict] = []
    for model_str in sort_model_ids_for_display(model_ids):
        model_info = _model_info_dict(
            model_str,
            assigned_helpers=helpers_by_model.get(model_str, []),
            provider_access=access_by_model.get(model_str),
            require_provider_access=True,
        )
        if model_info is not None:
            available_models.append(model_info)
    if not any(model["available"] for model in available_models) and any(
        access.accessible is None for access in access_by_model.values()
    ):
        raise ApiError(
            503,
            ErrorCode.MODEL_ACCESS_UNAVAILABLE,
            "Model access verification is temporarily unavailable. Please retry.",
            headers={"Retry-After": "2"},
        )
    return available_models


# The chat model catalog (code-defined); the cap bounds the response, not today's catalog.
MODEL_LIST_LIMIT = 500


@router.get(
    "/models",
    summary="List Available Models",
    response_model=list[CatalogModelResponse],
    response_model_exclude_unset=True,
)
async def list_available_models(
    scope: Literal["tenant", "catalog"] = Query(
        "tenant",
        description=(
            "tenant: models enabled for the current tenant (default). "
            "catalog: full AgentFlow chat catalog, including open-source models."
        ),
    ),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    limit: Annotated[int, Query(ge=1, le=MODEL_LIST_LIMIT, description="Most models to return")] = MODEL_LIST_LIMIT,
) -> list[dict]:
    """List chat models for the signed-in tenant. Use catalog scope to browse the full chat model catalog.

    Tenant results include provider access and model availability. If access verification is temporarily
    unavailable and no model can be confirmed available, retry after the delay in the Retry-After header.
    """
    # Provider access is probed once inside ``tenant_model_payloads`` (bounded
    # deadline, folded into the dispatch-availability verdict) and every payload
    # carries the raw verdict -- there is no opt-in second probe.
    if scope == "catalog":
        available_models = catalog_model_payloads()
    else:
        available_models = await tenant_model_payloads(current_user)

    # Models come from the code catalog and the tenant's provider policy, so the cap applies to the built list.
    available_models = available_models[:limit]
    logger.info(f"Returning {len(available_models)} available models (scope={scope})")
    return available_models
