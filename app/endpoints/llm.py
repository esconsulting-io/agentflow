# pyright: reportArgumentType=false
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from datetime import datetime
import json
import logging
import time
from typing import Annotated, Any, Literal, TypeAlias, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.responses import JSONResponse
import litellm
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from app.api_errors import ApiError, api_error_responses
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_LLM_KEY_RESOLVE_SCOPE,
    MACHINE_TENANT_ADMIN_SCOPE,
    principal_has_scope,
    require_scoped_machine_principal,
    require_tenant_admin_principal,
    require_user_or_scoped_machine_principal,
)
from app.endpoints.shared import SuccessResponse
from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
    get_current_principal,
    get_current_user,
)
from config.settings import (
    DEFAULT_RECOMMENDER_SYSTEM_PROMPT,
)
from framework.agents.conversation_memory import MemoryConfig
from framework.billing.provider_billing_identity import byo_billing_scope_id
from framework.connections.workspace_keys import resolve_external_api_key
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.integrations.manifests import is_external_api_key_provider
from framework.llm import provider_model_access
from framework.llm.council_models import CouncilModels
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.llm_config import (
    LLMGenerationConfig,
    validate_top_p_value,
)
from framework.llm.model_registry import (
    MODEL_CAPABILITIES_CONTRACT_VERSION,
    ImageGenerationCapabilities,
    ImageGenerationModelId,
    ModelOutputLimitUnavailableError,
    ResponsesAPIRequiredError,
    get_decision_model_ids,
    get_image_generation_model_ids,
    get_model_catalog_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    is_model_catalog_candidate,
    public_rate_table,
    sampling_constraints_payload,
    serialize_rate_table,
    sort_model_ids_for_display,
    supports_tools,
    supports_vision,
)
from framework.llm.operation_catalog import DEFAULT_RERANKER_MODEL, RERANK_MODEL_NAMES, SUPPORTED_RERANK_MODEL_IDS
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.provider_model_access import (
    PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    ProviderCredentialValidationError,
    ProviderModelAccess,
    resolve_scope_provider_access,
    validate_candidate_provider_credentials,
)
from framework.llm.providers.bedrock_access import (
    BEDROCK_AUTH_MODE_API_KEY,
    BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
    BEDROCK_AUTH_MODE_KEY,
    BEDROCK_PROVIDER_ID,
    BEDROCK_REGION_KEY,
    BedrockCredentialPayload,
    BedrockModelDiscoveryError,
    validate_bedrock_auth_mode,
    validate_bedrock_region,
    validate_bedrock_secret_value,
)
from framework.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    background_reasoning_for_model,
    reasoning_capability_payload,
    supported_reasoning_efforts_payload,
)
from framework.llm.response_formats import strict_json_schema
from framework.llm.usage_helpers import usage_field
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.observability.metrics import safe_histogram, safe_increment
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.personalization import validate_verbosity
from framework.services import ServiceRegistry
from framework.services.agent_chat_error_classifier import ERROR_CLASSIFICATION_KEYS, classify_agent_chat_error
from framework.services.follow_up_suggestions import FollowUpSuggestion, generate_follow_up_suggestions
from framework.services.image_generation_service import (
    available_image_generation_models,
)
from framework.services.tenant_llm_service import (
    ModelAccessReferenced,
    ResolvedTenantModel,
    TenantLLMService,
    TenantModelPolicyError,
    TenantProviderConfigurationSnapshot,
    get_supported_byo_model_ids,
    get_supported_embedding_model_ids,
    get_supported_provider_ids,
    get_tenant_llm_service,
    is_supported_provider_id,
    resolve_chat_model_from_policy,
    resolve_model_access_availability,
)
from framework.streaming.capacity import acquire_sse_slot_or_503
from framework.streaming.response import create_sse_response
from framework.streaming.run_contract import RUN_SSE_MEDIA
from framework.utils.kwargs_utils import build_call_id

# Router with authentication required for all routes
router = APIRouter(
    prefix="/llm",
    tags=["llm"],
)
internal_router = APIRouter(
    prefix="/internal/llm",
    tags=["llm"],
)


class GenerationConfigValidationRequest(BaseModel):
    """A bounded batch of generation configurations to validate."""

    model_config = ConfigDict(extra="forbid", strict=True)

    configs: list[dict[str, Any]] = Field(min_length=1, max_length=100)


class GenerationConfigValidationError(BaseModel):
    """One config path rejected by the canonical model registry."""

    index: int = Field(ge=0)
    path: str = Field(min_length=1)
    message: str = Field(min_length=1)


class GenerationConfigValidationResponse(BaseModel):
    """The result of validating every config in a request."""

    valid: bool
    errors: list[GenerationConfigValidationError]


logger = get_logger()
API_KEY_TEST_MAX_MODELS = 2
RECOMMEND_MAX_TOKENS = 512
_LLM_ENDPOINT_ERRORS = (ConnectionError, TimeoutError, litellm.exceptions.OpenAIError)
_LLM_MODEL_CAPABILITY_ERRORS = (ReasoningNotSupportedError, ResponsesAPIRequiredError)
LLMChatHelper: TypeAlias = Literal[
    AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
    AgentFlowLLMHelper.WELCOME_INTRO,
]
LLMChatOutcome: TypeAlias = Literal["success", "failure"]
_LLM_CHAT_SOURCE_UNSPECIFIED = "unspecified"
_LLM_CHAT_COMPLETED_METRIC = "llm.chat.completed"
_LLM_CHAT_DURATION_METRIC = "llm.chat.duration_ms"
_LLM_CHAT_HANDLER_DURATION_METRIC = "llm.chat.handler_total_ms"


def _classified_llm_http_detail(
    error: BaseException,
    default_message: str,
    *,
    model: str | None = None,
) -> dict[str, Any]:
    classification = classify_agent_chat_error(
        error_type=type(error).__name__,
        error_message=str(error),
        exc=error,
        model=model,
    )
    user_message = classification.pop("user_message", None)
    return {
        "message": user_message if isinstance(user_message, str) and user_message else default_message,
        "error_type": type(error).__name__,
        **classification,
    }


@internal_router.post("/config/validate", response_model=GenerationConfigValidationResponse)
async def validate_generation_configs(
    request: GenerationConfigValidationRequest,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> GenerationConfigValidationResponse:
    """Validate generation settings without provider calls or tenant credential resolution."""
    require_scoped_machine_principal(
        current_user,
        required_scope=MACHINE_AGENT_CHAT_SCOPE,
        detail="This endpoint requires a machine principal.",
    )

    errors: list[GenerationConfigValidationError] = []
    for index, config in enumerate(request.configs):
        try:
            LLMGenerationConfig.model_validate(config)
        except ValidationError as exc:
            for error in exc.errors():
                location = ".".join(str(part) for part in error["loc"])
                errors.append(
                    GenerationConfigValidationError(
                        index=index,
                        path=location or "config",
                        message=str(error["msg"]),
                    )
                )
    return GenerationConfigValidationResponse(valid=not errors, errors=errors)


class ChatContentPart(BaseModel):
    """OpenAI-compatible message content part."""

    model_config = ConfigDict(extra="allow")

    type: str
    text: str | None = None
    image_url: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_content_part_shape(self) -> "ChatContentPart":
        if self.type in {"text", "input_text"} and self.text is None:
            raise ValueError("text content parts must include text")
        if self.type == "image_url" and self.image_url is None:
            raise ValueError("image_url content parts must include image_url")
        return self


class ChatToolFunction(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(..., min_length=1)
    arguments: str


class ChatToolCall(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = Field(..., min_length=1)
    type: Literal["function"]
    function: ChatToolFunction


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool", "developer", "function"]
    content: str | list[ChatContentPart] | None = None
    # Assistant turns with tool calls carry content=None and a tool_calls list.
    tool_calls: list[ChatToolCall] | None = None
    # Tool/function-result turns reference the originating call.
    tool_call_id: str | None = None
    # Function/tool turns may carry a name.
    name: str | None = None

    @model_validator(mode="after")
    def _validate_provider_message_shape(self) -> "ChatMessage":
        if self.role != "assistant" and self.tool_calls is not None:
            raise ValueError("tool_calls are only valid on assistant messages")
        if self.role != "tool" and self.tool_call_id is not None:
            raise ValueError("tool_call_id is only valid on tool messages")

        if self.role == "assistant":
            if self.tool_calls is not None and not self.tool_calls:
                raise ValueError("assistant tool_calls must not be empty")
            if self.content is None and not self.tool_calls:
                raise ValueError("assistant messages must have content or tool_calls")
            return self

        if self.content is None:
            raise ValueError(f"{self.role} messages must have content")
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("tool messages must include tool_call_id")
        if self.role == "function" and not self.name:
            raise ValueError("function messages must include name")
        return self


def _validate_agent_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("agent_id must be a string")
    if not value:
        raise ValueError("agent_id must be a non-empty canonical id")
    if len(value) != 36 or any(value[index] != "-" for index in (8, 13, 18, 23)):
        raise ValueError("agent_id must be a hyphenated canonical UUID")
    # Do not case-normalize: agent_id is an exact request contract and must already be canonical lowercase.
    if value != value.lower():
        raise ValueError("agent_id must be a lowercase canonical UUID")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("agent_id must be a canonical UUID") from exc
    if str(parsed) != value:
        raise ValueError("agent_id must be a canonical UUID")
    return value


def _request_agent_id_or_422(value: str | None) -> str | None:
    try:
        return _validate_agent_id(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _utility_usage_context(
    agent_id: str | None,
    *,
    budget_context: Any | None = None,
) -> LLMUsageContext:
    """Attribution context for a ``/llm/*`` utility call.

    Attributes to the requesting agent when the client supplies ``agent_id``;
    otherwise (autocomplete, KB-creation helpers that omit it) the call is
    platform utility work, so it lands in the reserved "System" bucket rather
    than "Unattributed".
    """
    if agent_id:
        return LLMUsageContext(agent_id=agent_id, budget_context=budget_context)
    return LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME, budget_context=budget_context)


def _llm_chat_source_tag(source: str | None) -> str:
    return source or _LLM_CHAT_SOURCE_UNSPECIFIED


def _llm_chat_observability_tags(
    *,
    source: str | None,
    model: str,
    outcome: LLMChatOutcome,
) -> list[str]:
    return [f"source:{_llm_chat_source_tag(source)}", f"model:{model}", "stream:false", f"outcome:{outcome}"]


def _emit_llm_chat_completion_observability(
    *,
    source: str | None,
    model: str,
    agent_id: str | None,
    tenant_id: str,
    llm_ms: float,
    total_ms: float,
    usage: dict[str, Any] | None,
    has_content: bool,
    outcome: LLMChatOutcome,
    error: BaseException | None = None,
) -> None:
    tags = _llm_chat_observability_tags(source=source, model=model, outcome=outcome)
    safe_increment(_LLM_CHAT_COMPLETED_METRIC, tags=tags)
    safe_histogram(_LLM_CHAT_DURATION_METRIC, llm_ms, tags=tags)
    safe_histogram(_LLM_CHAT_HANDLER_DURATION_METRIC, total_ms, tags=tags)
    data = {
        "source": _llm_chat_source_tag(source),
        "model": model,
        "agent_id": agent_id,
        "tenant_id": tenant_id,
        "stream": False,
        "outcome": outcome,
        "llm_ms": round(llm_ms, 1),
        "handler_total_ms": round(total_ms, 1),
        "prompt_tokens": usage.get("prompt_tokens") if usage else None,
        "completion_tokens": usage.get("completion_tokens") if usage else None,
        "total_tokens": usage.get("total_tokens") if usage else None,
        "has_content": has_content,
        "error": str(error) if error else None,
        "error_type": type(error).__name__ if error else None,
    }
    try:
        logger.info("LLM chat request completed", event="llm.chat.completed", data=data)
    except Exception as exc:  # noqa: BLE001 - observability logging must not affect the request path
        logging.getLogger(__name__).warning(
            "Failed to emit llm.chat.completed observability log: %s",
            exc,
        )


class LLMChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(..., min_length=1)

    # Agent whose chat surface issued this request; recorded on the usage row.
    agent_id: str | None = None
    # AgentFlow-owned helper whose tenant-admin model assignment should be used.
    helper: LLMChatHelper | None = None

    # Core generation params
    model: str | None = Field(default=None, description="Model id (provider/model). Defaults to config.")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = True

    # Advanced params
    tools: list[dict[str, Any]] | None = None
    tool_choice: Literal["auto", "required", "none"] | None = "auto"
    response_format: dict[str, Any] | None = None
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    verbosity: str | None = None
    stop: list[str] | None = None
    seed: int | None = None

    # Reasoning controls
    reasoning: ReasoningConfig | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: StrictBool | None = None

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None

    @model_validator(mode="after")
    def validate_helper_model_contract(self) -> "LLMChatRequest":
        if self.helper is not None and self.model is not None:
            raise ValueError("model must be omitted when helper is set")
        return self


class AutocompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partial_prompt: str = Field(..., description="Current input text to complete")
    max_tokens: int = Field(default=20, ge=1, le=100, description="Max tokens for completion")
    agent_id: str | None = None


class AutocompleteResponse(BaseModel):
    completion: str = Field(..., description="The suggested completion text")
    model: str | None = Field(..., description="Model used for completion, or null when autocomplete is unavailable")


def _extract_chunk_content(chunk: Any) -> str | None:
    if not chunk.choices:
        return None
    return chunk.choices[0].delta.content


def _extract_finish_reason(chunk: Any) -> str | None:
    if not chunk.choices:
        return None
    return chunk.choices[0].finish_reason


class LLMChatTokenUsage(BaseModel):
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


class LLMChatResponse(BaseModel):
    content: str | None
    model: str | None
    usage: LLMChatTokenUsage | None


@router.post("/chat", responses={200: {"model": LLMChatResponse, "content": {"text/event-stream": RUN_SSE_MEDIA}}})
async def llm_chat(
    request: LLMChatRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
):
    # Keep the explicit machine-token guard because the scoped dependency also
    # accepts normal user principals after constraining delegated user exchange.
    require_user_or_scoped_machine_principal(
        current_user,
        required_scope=MACHINE_AGENT_CHAT_SCOPE,
        detail="Machine token is missing required scope for LLM chat execution.",
    )
    current_user = await get_execution_principal(http_request, current_user)
    handler_start = time.perf_counter()
    agent_id = _request_agent_id_or_422(request.agent_id)

    messages: list[dict[str, Any]] = [msg.model_dump(exclude_none=True) for msg in request.messages]

    # Extract tenant_name from the authenticated principal for multi-tenant API key management.
    tenant_id = current_user.tenant_name
    observability_source = request.helper
    if request.helper is not None:
        resolved = await get_tenant_llm_service().resolve_helper_model(
            tenant_id,
            request.helper,
            principal=current_user,
        )
        if resolved is None:
            return JSONResponse(content={"content": None, "model": None, "usage": None})
    else:
        response_format_type = request.response_format.get("type") if request.response_format else None
        resolved = await _resolve_request_model(
            tenant_id=tenant_id,
            model=request.model,
            task="LLM chat",
            principal=current_user,
            require_tools=bool(request.tools),
            require_json_object=response_format_type == "json_object",
            require_json_schema=response_format_type == "json_schema",
        )
    model = resolved.model
    try:
        max_tokens = MemoryConfig().output_token_limit_for(model, request.max_tokens)
    except ModelOutputLimitUnavailableError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if request.top_p is not None:
        try:
            validate_top_p_value(model, request.top_p, field_name="request")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e
    usage_context = _utility_usage_context(agent_id, budget_context=current_user.runtime_budget_context)

    # Non-streaming path
    if not request.stream:
        llm_start = time.perf_counter()
        try:
            result = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=request.temperature,
                stream=False,
                tools=request.tools,
                tool_choice="auto" if request.tool_choice is None else request.tool_choice,
                response_format=request.response_format,
                max_tokens=max_tokens,
                top_p=request.top_p,
                frequency_penalty=request.frequency_penalty,
                presence_penalty=request.presence_penalty,
                verbosity=request.verbosity,
                stop=request.stop,
                seed=request.seed,
                reasoning=request.reasoning,
                include_reasoning=request.include_reasoning,
                tenant_id=tenant_id,
                allow_model_policy_fallback=False,
                context=usage_context,
                _resolved_model=resolved,
            )
        except _LLM_MODEL_CAPABILITY_ERRORS as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_code": "model_capability_error",
                    "message": str(e),
                    "agent_id": agent_id,
                },
            ) from e
        except _LLM_ENDPOINT_ERRORS as e:
            llm_ms = (time.perf_counter() - llm_start) * 1000.0
            total_ms = (time.perf_counter() - handler_start) * 1000.0
            logger.warning(
                "LLM chat request failed",
                data={"agent_id": agent_id, "error": str(e), "error_type": type(e).__name__},
            )
            _emit_llm_chat_completion_observability(
                source=observability_source,
                model=model,
                agent_id=agent_id,
                tenant_id=tenant_id,
                llm_ms=llm_ms,
                total_ms=total_ms,
                usage=None,
                has_content=False,
                outcome="failure",
                error=e,
            )
            raise HTTPException(
                status_code=500,
                detail=_classified_llm_http_detail(e, "LLM chat request failed", model=model) | {"agent_id": agent_id},
            ) from e
        llm_ms = (time.perf_counter() - llm_start) * 1000.0

        content: str | None = result.choices[0].message.content if result.choices else None
        usage: dict[str, Any] | None = None
        if result.usage:
            usage = {key: usage_field(result.usage, key) for key in LLMChatTokenUsage.model_fields}
        total_ms = (time.perf_counter() - handler_start) * 1000.0
        _emit_llm_chat_completion_observability(
            source=observability_source,
            model=model,
            agent_id=agent_id,
            tenant_id=tenant_id,
            llm_ms=llm_ms,
            total_ms=total_ms,
            usage=usage,
            has_content=bool(content),
            outcome="success",
        )

        # Build standardized response
        response_data = {
            "content": content,
            "model": model,
            "usage": usage,
        }

        payload = response_data
        return JSONResponse(
            content=payload,
            headers={
                "X-LLM-Duration-ms": f"{llm_ms:.1f}",
                "X-Handler-Total-ms": f"{total_ms:.1f}",
            },
        )

    # Streaming path
    prep_ms = (time.perf_counter() - handler_start) * 1000.0

    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        # Create the provider stream before returning the SSE generator so setup
        # failures are logged with attribution context and mapped to HTTP 500.
        try:
            stream_iter = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=request.temperature,
                stream=True,
                tools=request.tools,
                tool_choice="auto" if request.tool_choice is None else request.tool_choice,
                response_format=request.response_format,
                max_tokens=max_tokens,
                top_p=request.top_p,
                frequency_penalty=request.frequency_penalty,
                presence_penalty=request.presence_penalty,
                verbosity=request.verbosity,
                stop=request.stop,
                seed=request.seed,
                reasoning=request.reasoning,
                include_reasoning=request.include_reasoning,
                tenant_id=tenant_id,
                allow_model_policy_fallback=False,
                context=usage_context,
                _resolved_model=resolved,
            )
        except _LLM_MODEL_CAPABILITY_ERRORS as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_code": "model_capability_error",
                    "message": str(e),
                    "agent_id": agent_id,
                },
            ) from e
        except _LLM_ENDPOINT_ERRORS as e:
            logger.warning(
                "LLM chat stream setup failed",
                data={"agent_id": agent_id, "error": str(e), "error_type": type(e).__name__},
            )
            raise HTTPException(
                status_code=500,
                detail=_classified_llm_http_detail(e, "LLM chat stream setup failed", model=model)
                | {"agent_id": agent_id},
            ) from e

        async def normalized_stream():
            call_id = build_call_id("llm_chat")
            ctx = ExecutionContext(call_id=call_id)
            metadata = EventMetadata(
                icon="sparkles",
                display_name="LLM Chat",
                description=f"Streaming response from {model}",
                content_type="text",
                additional_data={"agent_id": agent_id},
            )

            llm_start = time.perf_counter()
            first_logged = False
            accumulated_content = ""
            finish_reason = None

            try:
                # Emit START event inside the cleanup guard so closing the
                # SSE stream before the first provider chunk still closes
                # the underlying LiteLLM stream and releases its slot.
                yield Event.start(
                    call_id=call_id,
                    name="llm_chat",
                    role=ExecutionType.TOOL,
                    input={"model": model, "message_count": len(messages)},
                    metadata=metadata,
                    seq=ctx.next_seq(),
                )

                async for chunk in stream_iter:
                    if not first_logged:
                        ttft_ms = (time.perf_counter() - llm_start) * 1000.0
                        logger.info(f"[Latency] /llm/chat TTFT_ms={ttft_ms:.1f} model={model}")
                        first_logged = True

                    content_delta = _extract_chunk_content(chunk)
                    finish_reason = _extract_finish_reason(chunk) or finish_reason

                    if content_delta:
                        accumulated_content += content_delta
                        yield Event.delta(
                            call_id=call_id,
                            content=content_delta,
                            metadata=metadata,
                            seq=ctx.next_seq(),
                        )

            except _LLM_ENDPOINT_ERRORS as e:
                classification = classify_agent_chat_error(
                    error_type=type(e).__name__,
                    error_message=str(e),
                    exc=e,
                    request_id=call_id,
                    model=model,
                )
                user_message = classification.pop("user_message", None)
                error_event = Event.error(
                    call_id=call_id,
                    error_message=user_message if isinstance(user_message, str) and user_message else str(e),
                    error_type=type(e).__name__,
                    metadata=metadata,
                    seq=ctx.next_seq(),
                )
                cast(dict[str, Any], error_event.content).update(
                    {key: classification[key] for key in ERROR_CLASSIFICATION_KEYS if key in classification}
                )
                yield error_event
                return

            finally:
                close_stream = getattr(stream_iter, "aclose", None)
                if callable(close_stream):
                    close_stream_fn = cast(Callable[[], Awaitable[Any]], close_stream)
                    with contextlib.suppress(Exception):
                        await close_stream_fn()
                total_ms = (time.perf_counter() - llm_start) * 1000.0
                logger.info(f"[Latency] /llm/chat StreamTotal_ms={total_ms:.1f} model={model}")

            # Emit END event with result
            yield Event.end(
                call_id=call_id,
                result={
                    "content": accumulated_content,
                    "model": model,
                    "finish_reason": finish_reason,
                },
                metadata=metadata,
                seq=ctx.next_seq(),
            )

        # ``create_sse_response`` owns lazy consumption of this AsyncIterator
        # and releases the SSE slot when the StreamingResponse closes.
        event_stream: AsyncIterator[Event] = normalized_stream()
        resp = create_sse_response(event_stream, sse_lease=sse_lease)
        with contextlib.suppress(Exception):
            resp.headers["X-Handler-Prep-ms"] = f"{prep_ms:.1f}"
        return resp
    except BaseException:
        sse_lease.release()
        raise


# =========================
# Recommendation endpoint
# =========================


class LLMRecommendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_input: str
    candidates: list[str]
    system_prompt: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    agent_id: str | None = None


class RecommendationChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    index: StrictInt
    reason: str


class LLMRecommendationResponse(RecommendationChoice):
    model: str


@router.post("/recommend", response_model=LLMRecommendationResponse)
async def llm_recommend(
    request: LLMRecommendRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    current_user = await get_execution_principal(http_request, current_user)
    agent_id = _request_agent_id_or_422(request.agent_id)
    if not request.candidates or len(request.candidates) < 2:
        raise HTTPException(status_code=400, detail="At least two candidates are required")

    resolved = await _resolve_request_model(
        tenant_id=current_user.tenant_name,
        model=None,
        task="candidate recommendation",
        principal=current_user,
        require_json_schema=True,
    )
    model = resolved.model
    max_tokens = request.max_tokens if request.max_tokens is not None else RECOMMEND_MAX_TOKENS
    system_prompt = request.system_prompt or DEFAULT_RECOMMENDER_SYSTEM_PROMPT

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e

    # Build messages. Provide user input and enumerate candidates with indices.
    numbered = "\n\n".join(f"Candidate {index}:\n{candidate}" for index, candidate in enumerate(request.candidates))
    user_content = (
        "Context:\n"
        "You are comparing outputs from independent Agent Lab candidates for the same user request. "
        "Use the full candidate text to judge the final user-facing answer quality.\n\n"
        "Evaluation priority:\n"
        "1. Substantively answers the user's actual request.\n"
        "2. Correctness and grounding in the candidate's own evidence.\n"
        "3. Completeness for the requested task.\n"
        "4. Clarity and usefulness.\n"
        "5. Speed, brevity, trace size, candidate order, and verbosity only as tie-breakers among candidates with "
        "comparable answer quality.\n\n"
        "If one candidate answers the request and another does not, choose the answer regardless of speed.\n\n"
        "User input:\n"
        + request.user_input.strip()
        + "\n\n"
        + "Candidates (zero-based indices):\n"
        + numbered
        + "\n\n"
        + "Return your decision now."
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    recommend_schema = strict_json_schema(
        "llm_recommendation",
        properties={
            "index": {
                "type": "integer",
                "minimum": 0,
                "maximum": max(len(request.candidates) - 1, 0),
                "description": "Zero-based index of the chosen candidate.",
            },
            "reason": {"type": "string"},
        },
        required=["index", "reason"],
    )

    try:
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=request.temperature,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(model),
            max_tokens=max_tokens,
            response_format=recommend_schema,
            _resolved_model=resolved,
            tenant_id=current_user.tenant_name,
            allow_model_policy_fallback=False,
            context=_utility_usage_context(agent_id, budget_context=current_user.runtime_budget_context),
        )
    except _LLM_ENDPOINT_ERRORS as e:
        logger.warning(
            "LLM recommendation request failed",
            data={"agent_id": agent_id, "error": str(e), "error_type": type(e).__name__},
        )
        raise HTTPException(
            status_code=500,
            detail=_classified_llm_http_detail(e, "LLM recommendation request failed", model=model)
            | {"agent_id": agent_id},
        ) from e

    if not result.choices:
        raise HTTPException(status_code=500, detail="LLM returned no choices for recommendation")
    content = result.choices[0].message.content
    if not content:
        raise HTTPException(status_code=500, detail="LLM returned empty content for recommendation")

    try:
        obj = json.loads(content)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail="LLM returned non-JSON despite schema constraint") from e

    try:
        choice = RecommendationChoice.model_validate(obj)
    except ValidationError as exc:
        raise HTTPException(status_code=500, detail="LLM returned an invalid recommendation") from exc
    if not 0 <= choice.index < len(request.candidates):
        raise HTTPException(status_code=500, detail="LLM returned an out-of-range index")
    return LLMRecommendationResponse(index=choice.index, reason=choice.reason, model=model)


@router.post("/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_prompt(
    request: AutocompleteRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Generate a short inline completion when an autocomplete model is available."""
    current_user = await get_execution_principal(http_request, current_user)
    handler_start = time.perf_counter()
    agent_id = _request_agent_id_or_422(request.agent_id)

    # Cap max_tokens at 100 for performance, but ensure at least 50 for quality
    max_tokens = min(max(request.max_tokens, 50), 100)

    # Optimized system prompt for inline completions
    system_prompt = """You are an autocomplete assistant. The user is typing and you provide the next few words.

Rules:
- Return ONLY the continuation (the next words to add after what the user typed)
- Do NOT repeat any part of the user's input
- Do NOT add quotation marks, punctuation, or formatting around your response
- Keep it short: 3-8 words maximum
- Complete the current thought naturally
- No explanations or preamble"""

    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": request.partial_prompt}]

    resolved = await get_tenant_llm_service().resolve_helper_model(
        current_user.tenant_name,
        AgentFlowLLMHelper.AUTOCOMPLETE,
        principal=current_user,
    )
    if resolved is None:
        return AutocompleteResponse(completion="", model=None)
    model = resolved.model

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e
    llm_start = time.perf_counter()
    try:
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(model),
            max_tokens=max_tokens,
            tenant_id=current_user.tenant_name,
            allow_model_policy_fallback=False,
            context=_utility_usage_context(agent_id, budget_context=current_user.runtime_budget_context),
            _resolved_model=resolved,
        )
    except _LLM_ENDPOINT_ERRORS as e:
        logger.warning(
            "LLM autocomplete request failed",
            data={"agent_id": agent_id, "error": str(e), "error_type": type(e).__name__},
        )
        raise HTTPException(
            status_code=500,
            detail=_classified_llm_http_detail(e, "LLM autocomplete request failed", model=model)
            | {"agent_id": agent_id},
        ) from e
    llm_ms = (time.perf_counter() - llm_start) * 1000.0

    completion = (result.choices[0].message.content or "").strip() if result.choices else ""

    handler_ms = (time.perf_counter() - handler_start) * 1000.0
    logger.debug(
        f"Autocomplete: model={model}, llm={llm_ms:.1f}ms, total={handler_ms:.1f}ms, "
        f"input_len={len(request.partial_prompt)}, completion_len={len(completion)}"
    )

    return AutocompleteResponse(completion=completion, model=model)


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


def _provider_type(provider: str) -> str:
    normalized_provider = provider.strip().lower()
    if is_supported_provider_id(normalized_provider):
        return "llm"
    if is_external_api_key_provider(normalized_provider):
        return "external"
    return "unknown"


def _require_supported_llm_provider(provider: str) -> None:
    if not is_supported_provider_id(provider):
        raise ValueError(f"Unsupported LLM provider: {provider!r}")


def _api_key_provider_options(platform_providers: frozenset[str]) -> list[APIKeyProviderOption]:
    llm_provider_names = {
        "anthropic": "Anthropic",
        "cohere": "Cohere",
        "bedrock": "Amazon Bedrock",
        "google": "Google Gemini",
        "openai": "OpenAI",
        OPENROUTER_PROVIDER_ID: "OpenRouter",
        "xai": "xAI",
    }
    # External providers are surfaced by the integrations API, not here.
    return [
        APIKeyProviderOption(
            provider=provider,
            provider_type="llm",
            display_name=llm_provider_names.get(provider, provider),
            category="llm",
            env_vars=[],
            description="Tenant BYO LLM provider key.",
            platform_configured=provider in platform_providers,
        )
        for provider in sorted(get_supported_provider_ids())
    ]


def _configuration_response(config: Any, *, tenant_id: str) -> LLMConfigResponse:
    provider = str(config.provider).strip().lower()
    model_preferences = getattr(config, "model_preferences", None)
    auth_mode: str | None = None
    aws_region: str | None = None
    if provider == BEDROCK_PROVIDER_ID and isinstance(model_preferences, dict):
        auth_value = model_preferences.get(BEDROCK_AUTH_MODE_KEY)
        region_value = model_preferences.get(BEDROCK_REGION_KEY)
        auth_mode = auth_value if isinstance(auth_value, str) else None
        aws_region = region_value if isinstance(region_value, str) else None
    return LLMConfigResponse(
        uuid=config.uuid,
        provider=provider,
        provider_type=_provider_type(provider),
        has_custom_key=config.key_source == "tenant" and bool(config.encrypted_api_key),
        model_preferences=model_preferences,
        # Persisted selections remain visible even after a provider removes a
        # model. The client renders them as unavailable and preserves them on
        # subsequent saves; invocation validation still uses the model catalog.
        allowed_models=list(config.allowed_models),
        key_last_four=getattr(config, "key_last_four", None),
        billing_scope_id=byo_billing_scope_id(
            tenant_id=tenant_id,
            configuration_id=str(config.uuid),
            provider=provider,
        ),
        auth_mode=auth_mode,
        aws_region=aws_region,
        is_active=config.is_active,
    )


async def _configuration_list_response(tenant_id: str) -> LLMConfigListResponse:
    tenant_service = get_tenant_llm_service()
    configs, policy, helper_models = await tenant_service.get_model_configuration_snapshot(tenant_id)
    # External providers are managed via /api/v1/integrations as workspace
    # connections. Keep only LLM-provider rows so stale external rows left in
    # ``llm_configurations`` never surface here.
    llm_configs = [config for config in configs if is_supported_provider_id(config.provider)]
    catalog_model_ids = set(get_model_catalog_ids(agent_invocable=True))
    persisted_enabled_model_ids = set(policy.enabled_models)
    persisted_enabled_selectable_model_ids = {
        model_id
        for model_id in persisted_enabled_model_ids
        if get_model_category(model_id) in {"chat", "image_generation", "decision"}
    }
    candidate_options = [
        _model_option_from_id(model_id)
        for model_id in sort_model_ids_for_display(persisted_enabled_model_ids & catalog_model_ids)
    ]
    credential_mode: Literal["platform", "byo"] = policy.mode
    candidate_model_ids = [option.id for option in candidate_options]
    provider_access_by_model = await resolve_scope_provider_access(
        tenant_service,
        tenant_id=tenant_id,
        model_ids=candidate_model_ids,
        credential_mode=credential_mode,
        provider_snapshot=TenantProviderConfigurationSnapshot(tenant_id, tuple(configs)),
    )
    invocable_chat_model_ids = {
        option.id
        for candidate in candidate_options
        if (
            option := _annotate_model_access(
                candidate,
                provider_access=provider_access_by_model.get(candidate.id),
                require_provider_access=True,
            )
        ).category
        == "chat"
        and option.available
        and policy.is_model_enabled(option.id)
    }
    visible_helper_models = {
        helper: model if model is None or model in invocable_chat_model_ids else None
        for helper, model in helper_models.items()
    }
    # The models calls run on when they make no explicit choice, resolved through
    # the runtime waterfall (tenant default → tenant Default model → cheapest
    # capable enabled model). ``None`` when the tenant has no such invocable
    # model; the UI then shows nothing rather than a stale placeholder.
    visible_default_model = (
        policy.default_model if policy.default_model and policy.default_model in invocable_chat_model_ids else None
    )
    try:
        resolved_default_model: str | None = resolve_chat_model_from_policy(
            policy, (), task="a call with no explicit model", tenant_id=tenant_id
        )
    except TenantModelPolicyError:
        resolved_default_model = None
    if resolved_default_model not in invocable_chat_model_ids:
        resolved_default_model = None
    resolved_helper_models = {
        helper.value: (
            resolved.model
            if (resolved := TenantLLMService.helper_model_for_policy(policy, helper_models, helper)) is not None
            and resolved.model in invocable_chat_model_ids
            else None
        )
        for helper in AgentFlowLLMHelper
    }
    image_models = await available_image_generation_models(tenant_id, policy=policy, configurations=configs)
    configuration_responses = [_configuration_response(config, tenant_id=tenant_id) for config in llm_configs]
    return LLMConfigListResponse(
        mode=policy.mode,
        configurations=configuration_responses,
        allowed_models=sort_model_ids_for_display(
            model_id for config in configuration_responses for model_id in config.allowed_models
        ),
        enabled_models=sort_model_ids_for_display(persisted_enabled_selectable_model_ids),
        available_chat_models=sort_model_ids_for_display(invocable_chat_model_ids),
        enabled_embedding_models=sort_model_ids_for_display(policy.enabled_embedding_models),
        helper_models=visible_helper_models,
        resolved_helper_models=resolved_helper_models,
        default_model=visible_default_model,
        resolved_default_model=resolved_default_model,
        default_image_generation_model=policy.default_image_generation_model,
        resolved_image_generation_model=(
            policy.default_image_generation_model if policy.default_image_generation_model in image_models else None
        ),
        available_image_generation_models=image_models,
        default_decision_model=policy.default_decision_model,
        available_decision_models=[model for model in get_decision_model_ids() if policy.is_model_enabled(model)],
        default_council_models=list(policy.default_council_models),
        disabled_providers=sorted(policy.disabled_providers),
        provider_options=_api_key_provider_options(
            policy.configured_providers
            if policy.mode == "platform"
            else await tenant_service.platform_credentialed_providers()
        ),
    )


def _model_option_from_id(
    model_id: str,
    *,
    provider_access: ProviderModelAccess | None = None,
) -> LLMModelOption:
    provider = get_model_provider(model_id, default="unknown")
    spec = get_model_spec(model_id)
    name = spec.name if spec else RERANK_MODEL_NAMES.get(model_id, model_id.split("/", 1)[-1])
    availability = resolve_model_access_availability(
        model_id,
        provider_access=provider_access,
    )
    return LLMModelOption(
        id=model_id,
        provider=provider,
        name=name,
        category=get_model_category(model_id),
        catalog_source=spec.catalog_source if spec else None,
        supports_vision=supports_vision(model_id),
        image_generation=spec.image_generation if spec else None,
        decision_question_types=list(spec.decision_question_types) if spec else [],
        supports_tools=supports_tools(model_id),
        supports_json_schema_response_format=bool(spec and spec.supports_json_schema_response_format),
        supported_sampling_parameters=sorted(spec.supported_sampling_params) if spec else [],
        sampling_constraints=sampling_constraints_payload(spec) if spec else {},
        supported_text_verbosity=(
            list(spec.supported_text_verbosity) if spec and spec.supported_text_verbosity else None
        ),
        pricing_mode=availability.pricing_mode,
        cost_per_1k_tokens=public_rate_table(spec.cost_per_1k_tokens) if spec else None,
        cost_per_1k_tokens_exact=(
            serialize_rate_table(spec.cost_per_1k_tokens) if spec and spec.cost_per_1k_tokens else None
        ),
        long_context_token_threshold=spec.long_context_token_threshold if spec else None,
        long_context_cost_per_1k_tokens=public_rate_table(spec.long_context_cost_per_1k_tokens) if spec else None,
        long_context_cost_per_1k_tokens_exact=(
            serialize_rate_table(spec.long_context_cost_per_1k_tokens)
            if spec and spec.long_context_cost_per_1k_tokens
            else None
        ),
        context_window=spec.context_window if spec else None,
        max_tokens=spec.max_tokens if spec else None,
        supported_reasoning_efforts=supported_reasoning_efforts_payload(spec.reasoning) if spec else None,
        reasoning=reasoning_capability_payload(spec.reasoning) if spec else None,
        available=availability.available,
        availability_reason=availability.reason,
        provider_accessible=provider_access.accessible if provider_access is not None else None,
        provider_access_reason=provider_access.reason if provider_access is not None else None,
    )


def _annotate_model_access(
    option: LLMModelOption,
    *,
    provider_access: ProviderModelAccess | None = None,
    require_provider_access: bool = False,
) -> LLMModelOption:
    """Annotate credential access without querying or overriding catalog prices."""
    availability = resolve_model_access_availability(
        option.id,
        provider_access=provider_access,
        require_provider_access=require_provider_access,
    )
    updates: dict[str, object] = {
        "available": availability.available,
        "availability_reason": availability.reason,
        "pricing_mode": availability.pricing_mode,
        "provider_accessible": provider_access.accessible if provider_access is not None else None,
        "provider_access_reason": provider_access.reason if provider_access is not None else None,
    }
    return option.model_copy(update=updates)


async def _model_options_for_tenant(
    tenant_id: str,
    *,
    refresh_bedrock: bool = False,
    category: Literal["rerank", "image_generation", "decision"] | None = None,
) -> tuple[list[LLMModelOption], list[LLMModelOption], str | None]:
    supported_embedding_model_ids = get_supported_embedding_model_ids()
    service = get_tenant_llm_service()
    if category == "image_generation":
        configs, policy, _ = await service.get_model_configuration_snapshot(tenant_id)
        available = await available_image_generation_models(tenant_id, policy=policy, configurations=configs)
        return (
            [
                _model_option_from_id(model).model_copy(
                    update={
                        "available": model in available,
                        "availability_reason": None
                        if model in available
                        else "Configure this provider and allow its image model in tenant settings.",
                    }
                )
                for model in get_image_generation_model_ids()
            ],
            [],
            policy.default_image_generation_model,
        )
    if category in {"rerank", "decision"}:
        # A rerank picker needs only its operation's credential probe. Unrelated
        # Bedrock discovery must not prevent editing this search-only setting.
        model_ids = get_decision_model_ids() if category == "decision" else sorted(SUPPORTED_RERANK_MODEL_IDS)
        policy = await service.get_model_policy(tenant_id)
        access = await provider_model_access.resolve_provider_model_access(
            tenant_id=tenant_id,
            model_ids=model_ids,
            credential_mode="active",
            deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
        )
        options = []
        for model_id in model_ids:
            option = _annotate_model_access(
                _model_option_from_id(model_id),
                provider_access=access.get(model_id),
                require_provider_access=True,
            )
            if not policy.is_model_enabled(model_id):
                option = option.model_copy(
                    update={"available": False, "availability_reason": "This model is disabled or not allowed."}
                )
            options.append(option)
        return options, [], policy.default_decision_model if category == "decision" else None
    try:
        configurations = await service.get_tenant_configurations(tenant_id)
    except ProgrammingError as exc:
        if sqlstate(exc) != PG_UNDEFINED_TABLE:
            raise
        # The per-provider reads this snapshot replaces treated a missing
        # llm_configurations table as "no tenant key"; keep listing the catalog.
        configurations = []
    provider_snapshot = TenantProviderConfigurationSnapshot(tenant_id, tuple(configurations))
    supported_model_ids = get_supported_byo_model_ids()
    if refresh_bedrock:
        discovered_model_ids = {
            model.id
            for model in await service.discover_tenant_bedrock_models(
                tenant_id, refresh=True, provider_snapshot=provider_snapshot
            )
        }
    else:
        discovered_model_ids = await service.get_tenant_bedrock_discovered_model_ids(
            tenant_id, provider_snapshot=provider_snapshot
        )
    credential_candidates = set(supported_model_ids)
    credential_candidates.update(discovered_model_ids)
    supported_order = {model_id: index for index, model_id in enumerate(supported_model_ids)}

    def display_order(value: str) -> tuple[int, str]:
        return supported_order.get(value, len(supported_order)), value

    # The AgentFlow catalog is tenant-independent. Tenant Bedrock discovery is
    # still used for credential-specific validation, but must not hide static
    # platform models from the admin catalog while /models can serve them.
    credential_model_ids = {
        model_id
        for model_id in credential_candidates
        if (
            model_id in supported_embedding_model_ids
            or model_id in SUPPORTED_RERANK_MODEL_IDS
            or model_id in get_image_generation_model_ids()
            or is_model_catalog_candidate(model_id)
            or model_id in discovered_model_ids
        )
        and (get_model_category(model_id) != "embedding" or model_id in supported_embedding_model_ids)
        and (get_model_category(model_id) != "chat" or supports_tools(model_id))
    }
    agentflow_catalog_models = [
        _model_option_from_id(model_id)
        for model_id in dict.fromkeys(
            [
                *get_model_catalog_ids(agent_invocable=False),
                *supported_embedding_model_ids,
                *sorted(SUPPORTED_RERANK_MODEL_IDS),
                *get_image_generation_model_ids(),
                *get_decision_model_ids(),
            ]
        )
    ]
    byo_credential_models = [
        _model_option_from_id(model_id) for model_id in sorted(credential_model_ids, key=display_order)
    ]
    platform_model_ids = [option.id for option in agentflow_catalog_models]
    byo_model_ids = [option.id for option in byo_credential_models]
    (
        platform_access_by_model,
        byo_access_by_model,
    ) = await asyncio.gather(
        resolve_scope_provider_access(
            service,
            tenant_id=tenant_id,
            model_ids=platform_model_ids,
            credential_mode="platform",
            provider_snapshot=provider_snapshot,
        ),
        resolve_scope_provider_access(
            service,
            tenant_id=tenant_id,
            model_ids=byo_model_ids,
            credential_mode="byo",
            provider_snapshot=provider_snapshot,
        ),
    )
    return (
        [
            _annotate_model_access(
                option,
                provider_access=platform_access_by_model.get(option.id),
                require_provider_access=option.category in {"embedding", "rerank", "decision"},
            )
            for option in agentflow_catalog_models
        ],
        [
            _annotate_model_access(
                option,
                provider_access=byo_access_by_model.get(option.id),
                require_provider_access=option.category in {"embedding", "rerank", "decision"},
            )
            for option in byo_credential_models
        ],
        None,
    )


async def _byo_model_options_for_bedrock_payload(
    payload: BedrockCredentialPayload,
) -> list[LLMModelOption]:
    service = get_tenant_llm_service()
    discovered = await service.discover_bedrock_models_from_payload(payload)
    credential_model_ids = {model.id for model in discovered if supports_tools(model.id)}
    return [
        _model_option_from_id(model_id, provider_access=ProviderModelAccess(accessible=True))
        for model_id in sorted(credential_model_ids)
    ]


def _sanitize_provider_error(error: Exception) -> str:
    if isinstance(error, ProviderCredentialValidationError):
        if error.code == "model_not_accessible" and error.model_id:
            return f"This API key does not include access to {error.model_id}."
        if error.code == "credential_rejected":
            return "The provider rejected this API key."
        if error.code == "provider_timeout":
            return "The provider key test timed out."
    provider_error = str(error).strip()
    if not provider_error:
        return "API key validation failed"
    lowered = provider_error.lower()
    if "invalid" in lowered or "unauthorized" in lowered or "authentication" in lowered:
        return "The provider rejected this API key."
    if "timeout" in lowered or "timed out" in lowered:
        return "The provider key test timed out."
    return "API key validation failed."


def _model_test_plan(
    models: list[str] | None,
    provider: str,
    *,
    additional_supported_model_ids: set[str] | frozenset[str] | None = None,
) -> tuple[list[str], str | None]:
    _require_supported_llm_provider(provider)
    supported = set(get_supported_byo_model_ids(provider))
    if provider == BEDROCK_PROVIDER_ID:
        supported &= set(additional_supported_model_ids or ())
    test_models = {
        "cohere": DEFAULT_RERANKER_MODEL,
        "openai": "openai/gpt-5.4-nano",
        "anthropic": "anthropic/claude-haiku-4-5-20251001",
        "google": "gemini/gemini-3.5-flash-lite",
        OPENROUTER_PROVIDER_ID: "openrouter/openai/gpt-5.4-nano",
        "xai": "xai/grok-4.3",
    }
    if models is None:
        if provider == BEDROCK_PROVIDER_ID:
            candidates = sorted(supported)[:1]
            if not candidates:
                return [], "No supported Bedrock chat models were returned by discovery."
        else:
            default_model = test_models.get(provider)
            candidates = [default_model] if default_model else []
    else:
        if not models:
            return [], "Provide at least one model to test, or omit models to use the provider default."
        candidates = models

    validated: list[str] = []
    for raw_model in candidates:
        model = raw_model
        if not model:
            return [], "Model id cannot be empty."
        if model != model.strip():
            return [], "Model id cannot include leading or trailing whitespace."
        if model not in supported or get_model_provider(model, default="") != provider:
            return [], f"Model {model!r} is not supported for provider {provider!r}."
        if model in validated:
            return [], f"Duplicate model id: {model!r}."
        validated.append(model)
    if len(validated) > API_KEY_TEST_MAX_MODELS:
        return [], f"Test at most {API_KEY_TEST_MAX_MODELS} models per API key check."
    return validated, None


def _models_to_test(
    models: list[str] | None,
    provider: str,
    *,
    additional_supported_model_ids: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Build a model test plan for internal callers that use exception semantics."""
    test_models, error = _model_test_plan(
        models,
        provider,
        additional_supported_model_ids=additional_supported_model_ids,
    )
    if error is not None:
        raise ValueError(error)
    return test_models


def _bedrock_payload_from_request(request: SaveLLMConfigRequest | TestAPIKeyRequest) -> BedrockCredentialPayload:
    auth_mode = validate_bedrock_auth_mode(request.auth_mode, default_api_key=True)
    aws_region = validate_bedrock_region(request.aws_region)

    if auth_mode == BEDROCK_AUTH_MODE_API_KEY:
        api_key = validate_bedrock_secret_value(request.api_key, "api_key")
        return BedrockCredentialPayload(
            auth_mode=BEDROCK_AUTH_MODE_API_KEY,
            aws_region=aws_region,
            api_key=api_key,
        )

    access_key_id = validate_bedrock_secret_value(request.aws_access_key_id, "aws_access_key_id")
    secret_access_key = validate_bedrock_secret_value(request.aws_secret_access_key, "aws_secret_access_key")
    session_token = (
        validate_bedrock_secret_value(request.aws_session_token, "aws_session_token")
        if request.aws_session_token is not None
        else None
    )
    return BedrockCredentialPayload(
        auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
        aws_region=aws_region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        aws_session_token=session_token or None,
    )


def _reject_bedrock_fields_for_non_bedrock(request: SaveLLMConfigRequest | TestAPIKeyRequest, provider: str) -> None:
    if provider == BEDROCK_PROVIDER_ID:
        return
    if any(
        value is not None
        for value in (
            request.auth_mode,
            request.aws_region,
            request.aws_access_key_id,
            request.aws_secret_access_key,
            request.aws_session_token,
        )
    ):
        raise ValueError("Bedrock auth fields are only valid for provider 'bedrock'.")


async def _resolve_request_model(
    *,
    tenant_id: str,
    model: str | None,
    task: str,
    principal: AuthenticatedPrincipal,
    require_tools: bool = False,
    require_json_object: bool = False,
    require_json_schema: bool = False,
) -> ResolvedTenantModel:
    """A requested model must pass the tenant policy as is; without one the model waterfall picks it."""
    return await get_tenant_llm_service().resolve_model(
        tenant_id,
        model,
        task=task,
        principal=principal,
        allow_fallback=model is None,
        require_tools=require_tools,
        require_json_object=require_json_object,
        require_json_schema=require_json_schema,
    )


@router.post("/config", response_model=LLMConfigResponse)
async def save_llm_configuration(
    request: SaveLLMConfigRequest, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
):
    """
    Save or update a tenant API key configuration.

    This endpoint allows tenants to:
    - Provide their own LLM and tool API keys (encrypted and stored securely)
    - Set model preferences for LLM providers

    Args:
        request: Configuration data including provider and optional API key
        current_user: Authenticated user

    Returns:
        LLMConfigResponse with configuration details
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")

    try:
        request_provider = request.provider.strip().lower()
        if is_external_api_key_provider(request_provider):
            raise HTTPException(
                status_code=400,
                detail="External providers are configured via /api/v1/integrations",
            )
        _require_supported_llm_provider(request_provider)

        tenant_service = get_tenant_llm_service()
        _reject_bedrock_fields_for_non_bedrock(request, request_provider)
        # Check if config already exists
        configs = await tenant_service.get_tenant_configurations(current_user.tenant_name)
        existing = None
        for config in configs:
            config_provider = str(getattr(config, "provider", "")).strip().lower()
            if config_provider == request.provider.strip().lower():
                existing = config
                break

        if request_provider == BEDROCK_PROVIDER_ID and (
            request.api_key
            or request.auth_mode
            or request.aws_region
            or request.aws_access_key_id
            or request.aws_secret_access_key
            or request.aws_session_token
        ):
            config = await tenant_service.save_bedrock_credentials(
                tenant_id=current_user.tenant_name,
                auth_mode=request.auth_mode,
                aws_region=request.aws_region,
                api_key=request.api_key,
                aws_access_key_id=request.aws_access_key_id,
                aws_secret_access_key=request.aws_secret_access_key,
                aws_session_token=request.aws_session_token,
                user_id=current_user.user_id,
                model_preferences=request.model_preferences,
                allowed_models=request.allowed_models,
            )
        elif request_provider == BEDROCK_PROVIDER_ID and existing:
            config = await tenant_service.update_model_preferences(
                tenant_id=current_user.tenant_name,
                provider=request.provider,
                model_preferences=request.model_preferences,
                user_id=current_user.user_id,
                allowed_models=request.allowed_models,
            )
        elif request.api_key:
            # Save or update with tenant API key
            config = await tenant_service.save_tenant_key(
                tenant_id=current_user.tenant_name,
                provider=request.provider,
                api_key=request.api_key,
                user_id=current_user.user_id,
                model_preferences=request.model_preferences,
                allowed_models=request.allowed_models,
            )
        elif existing:
            # Update model preferences only (no API key change)
            config = await tenant_service.update_model_preferences(
                tenant_id=current_user.tenant_name,
                provider=request.provider,
                model_preferences=request.model_preferences,
                user_id=current_user.user_id,
                allowed_models=request.allowed_models,
            )
        else:
            # No config exists and no API key provided - can't create without key
            raise HTTPException(
                status_code=400,
                detail="Cannot create configuration without API key. Provide api_key to create new configuration.",
            )

        return _configuration_response(config, tenant_id=current_user.tenant_name)
    except ModelAccessReferenced as e:
        raise _model_access_conflict(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class LLMModelAccessSettingsResponse(BaseModel):
    """Saved tenant policy, without credential metadata or availability probes."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["platform", "byo"]
    enabled_models: list[str]
    enabled_embedding_models: list[str]
    disabled_providers: list[str]


@router.get("/model-access", response_model=LLMModelAccessSettingsResponse)
async def get_model_access_settings(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> LLMModelAccessSettingsResponse:
    """Let non-delegated users inspect saved selections in their verified tenant."""
    if (
        current_user.principal_kind != "human"
        or current_user.delegated_actor is not None
        or current_user.token_use == "runtime_session"
        or not any(
            principal_has_scope(current_user, scope) for scope in (MACHINE_AGENT_CHAT_SCOPE, MACHINE_TENANT_ADMIN_SCOPE)
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="This endpoint requires a non-delegated user with model access permission.",
        )
    try:
        saved = await get_tenant_llm_service().get_model_access_settings(current_user.tenant_name)
        return LLMModelAccessSettingsResponse(
            mode=saved.mode,
            enabled_models=list(saved.enabled_models),
            enabled_embedding_models=list(saved.enabled_embedding_models),
            disabled_providers=list(saved.disabled_providers),
        )
    except (ValueError, RuntimeError, OSError, SQLAlchemyError) as exc:
        raise HTTPException(status_code=503, detail="Saved model access settings are unavailable.") from exc


@router.get("/config", response_model=LLMConfigListResponse)
async def get_llm_configurations(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """
    Get all active LLM and external API key configurations for the current tenant.

    Returns:
        List of API key configurations (API keys are not returned, only metadata)
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    return await _configuration_list_response(current_user.tenant_name)


@router.put("/config/mode", response_model=LLMKeyModeResponse)
async def set_llm_key_mode(
    request: LLMKeyModeRequest, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
):
    """Switch the tenant between platform keys and encrypted BYO keys."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        mode = await get_tenant_llm_service().set_llm_key_mode(
            current_user.tenant_name,
            request.mode,
            updated_by=current_user.user_id,
        )
    except ModelAccessReferenced as e:
        raise _model_access_conflict(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return LLMKeyModeResponse(mode=mode)


@router.put("/config/availability", response_model=LLMConfigListResponse)
async def set_llm_model_availability(
    request: LLMModelAvailabilityRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Set tenant-wide provider gates and the explicit chat-model selection."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_model_availability(
            current_user.tenant_name,
            disabled_providers=request.disabled_providers,
            enabled_models=request.enabled_models,
            updated_by=current_user.user_id,
        )
    except ModelAccessReferenced as e:
        raise _model_access_conflict(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return await _configuration_list_response(current_user.tenant_name)


@router.put("/config/embedding-availability", response_model=LLMConfigListResponse)
async def set_llm_embedding_model_availability(
    request: LLMEmbeddingModelAvailabilityRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Set tenant-wide embedding-model availability independently of chat models."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_embedding_model_availability(
            current_user.tenant_name,
            enabled_embedding_models=request.enabled_embedding_models,
            updated_by=current_user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return await _configuration_list_response(current_user.tenant_name)


@router.put("/config/helper-models", response_model=LLMConfigListResponse)
async def set_llm_helper_models(
    request: LLMHelperModelsRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Replace the tenant-wide model assignments for AgentFlow-owned helpers."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_helper_models(
            current_user.tenant_name,
            request.helper_models,
            updated_by=current_user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return await _configuration_list_response(current_user.tenant_name)


@router.put(
    "/config/default-model",
    response_model=LLMConfigListResponse,
    responses=api_error_responses(422),
)
async def set_llm_default_model(
    request: LLMDefaultModelRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Set the tenant Default model (or clear it); calls without an explicit model run on it."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_default_model(
            current_user.tenant_name,
            request.default_model,
            updated_by=current_user.user_id,
        )
    except ValueError as exc:
        raise ApiError(
            422,
            "llm_default_model_invalid",
            str(exc),
            {"default_model": request.default_model},
        ) from exc
    return await _configuration_list_response(current_user.tenant_name)


@router.put("/config/image-generation-default", response_model=LLMConfigListResponse)
async def set_llm_image_generation_default(
    request: LLMImageGenerationDefaultRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Choose the tenant image model; null leaves image calls without an explicit model unavailable."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_default_image_generation_model(
            current_user.tenant_name,
            request.default_image_generation_model,
            updated_by=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _configuration_list_response(current_user.tenant_name)


@router.put("/config/council-default", response_model=LLMConfigListResponse)
async def set_llm_council_default(
    request: LLMCouncilDefaultRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Replace the workspace default council models."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_default_council_models(
            current_user.tenant_name,
            request.default_council_models,
            updated_by=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _configuration_list_response(current_user.tenant_name)


@router.get("/config/model-options", response_model=LLMModelOptionsResponse)
async def get_llm_model_options(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    refresh: bool = False,
    category: Annotated[Literal["rerank", "image_generation", "decision"] | None, Query()] = None,
):
    """Return the AgentFlow chat catalog plus non-chat BYO credential models."""
    if category not in {"image_generation", "decision"}:
        await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")

    try:
        catalog_options, credential_options, workspace_model = await _model_options_for_tenant(
            current_user.tenant_name,
            refresh_bedrock=refresh,
            category=category,
        )
    except BedrockModelDiscoveryError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return LLMModelOptionsResponse(
        agentflow_catalog_models=catalog_options,
        byo_credential_models=credential_options,
        workspace_model=workspace_model,
    )


@router.post("/config/model-options/discover", response_model=LLMModelOptionsResponse)
async def discover_llm_model_options(
    request: SaveLLMConfigRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Discover provider model ids from unsaved credentials."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")

    provider = request.provider.strip().lower()
    if provider != BEDROCK_PROVIDER_ID:
        raise HTTPException(status_code=400, detail="Model discovery is only supported for provider 'bedrock'.")
    try:
        payload = _bedrock_payload_from_request(request)
        credential_options = await _byo_model_options_for_bedrock_payload(payload)
    except BedrockModelDiscoveryError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return LLMModelOptionsResponse(
        agentflow_catalog_models=[],
        byo_credential_models=credential_options,
    )


class CredentialTestResponse(BaseModel):
    valid: bool
    error: str | None
    tested_models: list[str] | None = None
    error_code: str | None = None
    provider: str | None = None
    model: str | None = None


@router.post(
    "/config/test-key",
    response_model=CredentialTestResponse,
    response_model_exclude_unset=True,
    openapi_extra={"x-agentflow-heavy-route": True},
)
async def test_api_key(
    request: TestAPIKeyRequest, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
):
    """Validate candidate credentials through provider-owned, non-billable APIs."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")

    provider = request.provider.strip().lower()
    additional_supported_model_ids: set[str] | None = None
    try:
        _require_supported_llm_provider(provider)
        _reject_bedrock_fields_for_non_bedrock(request, provider)
        if provider == BEDROCK_PROVIDER_ID:
            payload = _bedrock_payload_from_request(request)
            discovered_models = await get_tenant_llm_service().discover_bedrock_models_from_payload(payload)
            additional_supported_model_ids = {model.id for model in discovered_models}
        else:
            api_key = (request.api_key or "").strip()
            if not api_key:
                return {"valid": False, "error": "API key cannot be empty."}
    except BedrockModelDiscoveryError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except ValueError:
        return {"valid": False, "error": "Provider credentials are invalid."}
    test_models, model_error = _model_test_plan(
        request.models,
        provider,
        additional_supported_model_ids=additional_supported_model_ids,
    )
    if model_error is not None:
        return {"valid": False, "error": model_error}
    if not test_models:
        return {"valid": False, "error": f"Provider '{provider}' not supported"}
    try:
        if provider != BEDROCK_PROVIDER_ID:
            await validate_candidate_provider_credentials(
                provider=provider,
                api_key=api_key,
                model_ids=test_models,
            )
        return {"valid": True, "error": None, "tested_models": test_models}
    except ProviderCredentialValidationError as e:
        logger.debug(f"API key test failed for {provider}: {type(e).__name__}")
        return {
            "valid": False,
            "error": _sanitize_provider_error(e),
            "error_code": e.code,
            "provider": provider,
            "model": e.model_id,
        }


@router.delete("/config/{config_uuid}", response_model=SuccessResponse)
async def delete_llm_configuration(
    config_uuid: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
):
    """
    Delete (soft delete) a tenant API key configuration.

    Args:
        config_uuid: UUID of configuration to delete
        current_user: Authenticated user

    Returns:
        {"success": bool}
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    tenant_service = get_tenant_llm_service()

    try:
        success = await tenant_service.delete_tenant_key(
            tenant_id=current_user.tenant_name, config_uuid=config_uuid, user_id=current_user.user_id
        )
    except ModelAccessReferenced as e:
        raise _model_access_conflict(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if not success:
        raise HTTPException(status_code=404, detail="Configuration not found")

    return SuccessResponse(success=True)


def _model_access_conflict(error: ModelAccessReferenced) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "model_access_referenced",
            "message": str(error),
            "agent_ids": error.agent_ids,
            "agents": error.agents,
            "model_ids": error.model_ids,
        },
    )


class ResolvedLLMKeyResponse(BaseModel):
    api_key: str | None


@internal_router.get("/config/resolve-key/{provider}", response_model=ResolvedLLMKeyResponse)
async def resolve_llm_api_key(provider: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Resolve the effective API key for a provider inside the current tenant scope."""
    require_scoped_machine_principal(
        current_user,
        required_scope=MACHINE_LLM_KEY_RESOLVE_SCOPE,
        detail="This endpoint requires a machine principal.",
    )

    try:
        normalized_provider = provider.strip().lower()
        if is_external_api_key_provider(normalized_provider):
            api_key = await resolve_external_api_key(normalized_provider, tenant_id=current_user.tenant_name)
        else:
            api_key = await get_tenant_llm_service().get_api_key(current_user.tenant_name, normalized_provider)
        return {"api_key": api_key}
    except HTTPException:
        raise
    except Exception as e:
        # Do NOT interpolate `{e}` here — provider error bodies can contain
        # fragments of API-key material when the underlying service rejects a
        # malformed key. Log the exception via exc_info, which is captured by
        # a structured logger and shipped to the error-tracking backend where
        # access is restricted.
        logger.error(
            f"Failed to resolve API key for tenant={current_user.tenant_name} provider={provider}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to resolve API key") from e


class DecisionDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_decision_model: str | None


@router.put("/config/decision-default", response_model=LLMConfigListResponse)
async def set_decision_default(
    request: DecisionDefaultRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
):
    await require_tenant_admin_principal(principal, detail="This endpoint requires a tenant admin principal.")
    try:
        await get_tenant_llm_service().set_default_decision_model(
            principal.tenant_name, request.default_decision_model, updated_by=principal.user_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _configuration_list_response(principal.tenant_name)


class FollowUpMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str


class FollowUpSuggestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[FollowUpMessage] = Field(max_length=5)
    agent_id: str | None = None


class FollowUpSuggestionsResponse(BaseModel):
    suggestions: list[FollowUpSuggestion]


@router.post("/follow-up-suggestions", response_model=FollowUpSuggestionsResponse)
async def follow_up_suggestions(
    request: FollowUpSuggestionsRequest,
    http_request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> FollowUpSuggestionsResponse:
    current_user = await get_execution_principal(http_request, current_user)
    suggestions = await generate_follow_up_suggestions(
        tenant_id=current_user.tenant_name,
        agent_id=_request_agent_id_or_422(request.agent_id),
        messages=[{"role": message.role, "content": message.content} for message in request.messages],
        principal=current_user,
    )
    return FollowUpSuggestionsResponse(suggestions=suggestions)
