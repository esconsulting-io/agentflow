"""Request and response models for tenant LLM configuration."""

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from agentflow_core.llm.council_models import CouncilModels
from agentflow_core.llm.model_registry import (
    MODEL_CAPABILITIES_CONTRACT_VERSION,
    ImageGenerationCapabilities,
    ImageGenerationModelId,
)

# =========================
# LLM Configuration Management
# =========================


class SaveLLMConfigRequest(BaseModel):
    """Request to save a tenant LLM or external API key configuration."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., description="LLM provider or external API key provider")
    api_key: str | None = Field(None, description="Optional custom API key to encrypt and store")
    auth_mode: str | None = Field(None, description="Optional Bedrock auth mode: api_key or aws_credentials")
    aws_region: str | None = Field(None, description="AWS region for Bedrock requests")
    aws_access_key_id: str | None = Field(None, description="AWS access key ID for Bedrock aws_credentials mode")
    aws_secret_access_key: str | None = Field(
        None,
        description="AWS secret access key for Bedrock aws_credentials mode",
    )
    aws_session_token: str | None = Field(None, description="Optional AWS session token for Bedrock")
    model_preferences: dict | None = Field(None, description="Model preferences for LLM providers")
    allowed_models: list[str] | None = Field(None, description="Provider models allowed for this BYO key")
    pricing_authorization: Literal["standard_list"] | None = None


class LLMConfigResponse(BaseModel):
    """LLM configuration response"""

    uuid: str
    provider: str
    provider_type: str
    has_custom_key: bool
    model_preferences: dict | None
    allowed_models: list[str]
    key_last_four: str | None = None
    billing_scope_id: str
    pricing_authorization: Literal["standard_list"] = "standard_list"
    auth_mode: str | None = None
    aws_region: str | None = None
    is_active: bool

    @model_serializer(mode="wrap")
    def _serialize_config_response(self, handler: Callable[["LLMConfigResponse"], dict[str, Any]]) -> dict[str, Any]:
        data = handler(self)
        if self.auth_mode is None:
            data.pop("auth_mode", None)
        if self.aws_region is None:
            data.pop("aws_region", None)
        return data


class APIKeyProviderOption(BaseModel):
    provider: str
    provider_type: str
    display_name: str
    category: str
    env_vars: list[str]
    description: str
    platform_configured: bool


class LLMConfigListResponse(BaseModel):
    mode: str
    configurations: list[LLMConfigResponse]
    allowed_models: list[str]
    enabled_models: list[str]
    available_chat_models: list[str]
    enabled_embedding_models: list[str]
    helper_models: dict[str, str | None] = Field(
        description=(
            "Explicit helper assignments: a model id, or null when the helper is off. A helper with no entry "
            "runs on the model waterfall."
        )
    )
    resolved_helper_models: dict[str, str | None] = Field(
        description="Per helper, the model it runs on now; null when the helper is off or nothing can run it."
    )
    default_model: str | None = Field(description="Tenant Default model; null when unset or no longer invocable.")
    resolved_default_model: str | None = Field(
        description=(
            "The model a call with no explicit model and no capability needs runs on now: "
            "the Default model, else the cheapest enabled chat model. Null when none is invocable."
        )
    )
    default_image_generation_model: str | None = Field(
        description="Workspace default image model, which an image call without a model runs on; null when unset."
    )
    resolved_image_generation_model: str | None = Field(
        description="The workspace default image model when it is available now; null when unset or unavailable."
    )
    default_decision_model: str | None
    available_decision_models: list[str]
    available_image_generation_models: list[str]
    default_council_models: list[str] = Field(
        description=(
            "Workspace default council models, in seat order: a model_council call without "
            "models seats: all of them, or the first council_size when the call sets one."
        )
    )
    disabled_providers: list[str]
    provider_options: list[APIKeyProviderOption]


class LLMKeyModeRequest(BaseModel):
    mode: Literal["platform", "byo"] = Field(..., description="Tenant LLM key mode: platform or byo")


class LLMKeyModeResponse(BaseModel):
    mode: str


class LLMModelAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disabled_providers: list[str]
    enabled_models: list[str]


class LLMEmbeddingModelAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled_embedding_models: list[str]


class LLMHelperModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    helper_models: dict[str, str | None] = Field(
        description=(
            "The complete explicit assignment: a model id per helper, or null to turn it off. A helper left out "
            "runs on the model waterfall (tenant Default model, then the cheapest enabled capable model)."
        )
    )


class LLMDefaultModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_model: str | None = Field(
        min_length=1,
        description="Tenant Default model (an enabled chat model); null clears it.",
    )


class LLMImageGenerationDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_image_generation_model: ImageGenerationModelId | None = None


class LLMCouncilDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_council_models: CouncilModels = Field(
        description=(
            "The complete list, in seat order: 2-5 distinct enabled chat models that produce strict JSON Schema."
        )
    )


class LLMModelOption(BaseModel):
    capability_contract_version: int = MODEL_CAPABILITIES_CONTRACT_VERSION
    id: str
    provider: str
    name: str
    category: Literal["chat", "embedding", "rerank", "image_generation", "decision"]
    catalog_source: str | None = None
    supports_vision: bool
    image_generation: ImageGenerationCapabilities | None = None
    decision_question_types: list[str] = Field(default_factory=list)
    supports_tools: bool
    supports_json_schema_response_format: bool
    supported_sampling_parameters: list[str]
    sampling_constraints: dict[str, dict[str, str | bool | None]]
    supported_text_verbosity: list[str] | None = None
    pricing_mode: Literal["rate_card", "provider_receipt", "unavailable"]
    rate_card_id: str | None = None
    rate_card_source: str | None = None
    rate_card_source_version: str | None = None
    rate_card_effective_from: datetime | None = None
    rate_card_entries: list[dict[str, object]] | None = None
    # ``None`` for a bucket means the provider or route publishes no rate for
    # that operation. Both projections keep the key so a client can tell that
    # apart from a payload that simply omitted it.
    cost_per_1k_tokens: dict[str, float | None] | None = None
    cost_per_1k_tokens_exact: dict[str, str | None] | None = None
    long_context_token_threshold: int | None = None
    long_context_cost_per_1k_tokens: dict[str, float | None] | None = None
    long_context_cost_per_1k_tokens_exact: dict[str, str | None] | None = None
    context_window: int | None = None
    max_tokens: int | None = None
    supported_reasoning_efforts: list[str] | None = None
    reasoning: dict[str, Any] | None = None
    available: bool
    availability_reason: str | None = None
    provider_accessible: bool | None = None
    provider_access_reason: str | None = None


class LLMModelOptionsResponse(BaseModel):
    agentflow_catalog_models: list[LLMModelOption]
    byo_credential_models: list[LLMModelOption]
    workspace_model: str | None = Field(
        default=None, description="Workspace model for the requested operation category."
    )


class TestAPIKeyRequest(BaseModel):
    """Request to test API key validity"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., description="LLM provider")
    api_key: str | None = Field(None, description="API key to test")
    auth_mode: str | None = Field(None, description="Optional Bedrock auth mode: api_key or aws_credentials")
    aws_region: str | None = Field(None, description="AWS region for Bedrock requests")
    aws_access_key_id: str | None = Field(None, description="AWS access key ID for Bedrock aws_credentials mode")
    aws_secret_access_key: str | None = Field(
        None,
        description="AWS secret access key for Bedrock aws_credentials mode",
    )
    aws_session_token: str | None = Field(None, description="Optional AWS session token for Bedrock")
    models: list[str] | None = Field(None, description="Optional provider model ids to test")


class LLMModelAccessSettingsResponse(BaseModel):
    """Saved tenant policy, without credential metadata or availability probes."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["platform", "byo"]
    enabled_models: list[str]
    enabled_embedding_models: list[str]
    disabled_providers: list[str]


class CredentialTestResponse(BaseModel):
    valid: bool
    error: str | None
    tested_models: list[str] | None = None
    error_code: str | None = None
    provider: str | None = None
    model: str | None = None


class ResolvedLLMKeyResponse(BaseModel):
    api_key: str | None


class DecisionDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_decision_model: str | None
