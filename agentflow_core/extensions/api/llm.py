"""Model selection, request validation and local estimation for extension-owned operations."""

from typing import TYPE_CHECKING

from framework.llm import tenant_resolution
from framework.llm.llm_config import LLMGenerationConfig, apply_llm_config_update
from framework.llm.model_registry import ModelSpec, get_model_spec, supports_json_schema_response_format
from framework.llm.reasoning import ReasoningConfig, background_reasoning_for_model
from framework.llm.usage_helpers import count_local_tokens
from framework.model_requests.response_formats import (
    JsonSchemaResponseValidationError,
    strict_json_schema,
    validate_json_schema_response,
)
from framework.tenant_models.tenant_llm_service import install_model_resolution

install_model_resolution()

if TYPE_CHECKING:
    from framework.llm.litellm_service import LiteLLMService
    from framework.llm.tenant_resolution import (
        ResolvedTenantModel as ResolvedTenantModel,
        resolve_task_model as resolve_task_model,
        resolve_tenant_model as resolve_tenant_model,
    )


def __getattr__(name: str) -> object:
    # Policy resolution depends on tenant services; keep declaration-only imports cold.
    if name in {"ResolvedTenantModel", "resolve_task_model", "resolve_tenant_model"}:
        return getattr(tenant_resolution, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_llm_service() -> "LiteLLMService":
    """Resolve the installation's dispatcher when an extension needs to call a model."""
    from framework.llm.litellm_service import (  # noqa: PLC0415  # LAYER-1[provider-runtime]: extension discovery must work before the provider and agent runtime is initialized
        get_llm_service as resolve_service,
    )

    return resolve_service()


__all__ = [
    "LLMGenerationConfig",
    "ModelSpec",
    "ReasoningConfig",
    "ResolvedTenantModel",
    "JsonSchemaResponseValidationError",
    "apply_llm_config_update",
    "background_reasoning_for_model",
    "count_local_tokens",
    "get_llm_service",
    "get_model_spec",
    "resolve_task_model",
    "resolve_tenant_model",
    "strict_json_schema",
    "supports_json_schema_response_format",
    "validate_json_schema_response",
]
