# pyright: reportArgumentType=false
from collections.abc import Awaitable, Callable
import contextlib
import json
import os
import time
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
import litellm
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import (
    MACHINE_LLM_KEY_RESOLVE_SCOPE,
    require_scoped_machine_principal,
    require_tenant_admin_principal,
)
from app.endpoints.shared import SuccessResponse
from app.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_AGENT_LLM_TEMPERATURE,
    DEFAULT_AGENT_MAX_TOKENS,
    DEFAULT_AUTOCOMPLETE_LLM_MODEL,
    DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE,
    DEFAULT_CHAT_REASONING_EFFORT,
    DEFAULT_RECOMMENDER_LLM_MODEL,
    DEFAULT_RECOMMENDER_LLM_TEMPERATURE,
    DEFAULT_RECOMMENDER_MAX_TOKENS,
    DEFAULT_RECOMMENDER_SYSTEM_PROMPT,
)
from framework.llm.http_client import install_shared_http_client
from framework.llm.litellm_service import TenantBudgetExceeded, UserBudgetExceeded
from framework.llm.model_registry import get_model_provider, get_model_spec, supports_vision
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.services import ServiceRegistry
from framework.services.tenant_external_api_key_service import (
    get_external_api_key_provider_options,
    get_tenant_external_api_key_service,
    is_external_api_key_provider,
    normalize_external_api_key_provider,
)
from framework.services.tenant_llm_service import (
    SUPPORTED_PROVIDER_IDS,
    TenantModelPolicyError,
    byo_model_category,
    get_supported_byo_model_ids,
    get_tenant_llm_service,
    is_byo_embedding_model,
)
from framework.utils.kwargs_utils import build_call_id
from framework.utils.sse import create_sse_response, release_sse_slot, try_acquire_sse_slot

# Router with authentication required for all routes
router = APIRouter(
    prefix="/llm",
    tags=["llm"],
)
internal_router = APIRouter(
    prefix="/internal/llm",
    tags=["llm"],
)
logger = get_logger()
API_KEY_TEST_MAX_MODELS = 2


class LLMChatRequest(BaseModel):
    system_prompt: str | None = None
    prompt: str | None = None
    messages: list[dict[str, Any]] | None = None

    # Core generation params
    model: str | None = Field(default=None, description="Model id (provider/model). Defaults to config.")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = True

    # Advanced params
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | None = "auto"
    response_format: dict[str, Any] | None = None
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    stop: list[str] | None = None
    seed: int | None = None

    # Reasoning controls
    reasoning_effort: str | None = None  # e.g., "none" | "low" | "medium" | "high" | "xhigh"


class LLMChatResponse(BaseModel):
    content: str | None
    model: str
    usage: dict[str, Any] | None = None


class AutocompleteRequest(BaseModel):
    partial_prompt: str = Field(..., description="Current input text to complete")
    model: str | None = Field(default=None, description="Model to use (defaults to user's selected model)")
    max_tokens: int = Field(default=20, ge=1, le=100, description="Max tokens for completion")


class AutocompleteResponse(BaseModel):
    completion: str = Field(..., description="The suggested completion text")
    model: str = Field(..., description="Model used for completion")


def _build_messages(req: LLMChatRequest, current_user: Auth0User) -> list[dict[str, Any]]:
    if req.messages and isinstance(req.messages, list) and len(req.messages) > 0:
        messages = req.messages
    else:
        if not req.prompt:
            raise HTTPException(status_code=400, detail="Either 'messages' or 'prompt' must be provided")
        messages = []
        if req.system_prompt:
            messages.append({"role": "system", "content": req.system_prompt})
        messages.append({"role": "user", "content": req.prompt})

    # Inject request-scoped user identity as a system hint (does not require DB persistence).
    # This allows the model to answer "what is my name" and to use signatures reliably.
    # Strip both candidates so whitespace-only ``name`` falls through to ``email``.
    display_name = (current_user.name or "").strip() or (current_user.email or "").strip()
    if display_name:
        messages.insert(0, {"role": "system", "content": f"<current_user>\nname: {display_name}\n</current_user>"})
    return messages


def _extract_chunk_content(chunk: Any) -> str | None:
    try:
        # Dict-like
        if isinstance(chunk, dict):
            choices = chunk.get("choices") or []
            if choices:
                c0 = choices[0]
                if isinstance(c0, dict):
                    delta = c0.get("delta") or {}
                    return delta.get("content")
        # Object-like
        if hasattr(chunk, "choices") and chunk.choices:
            choice0 = chunk.choices[0]
            delta = getattr(choice0, "delta", None)
            if delta is not None:
                return getattr(delta, "content", None)
        return None
    except (AttributeError, KeyError, IndexError, TypeError):
        return None


def _extract_finish_reason(obj: Any) -> str | None:
    try:
        if isinstance(obj, dict):
            choices = obj.get("choices") or []
            if choices:
                return choices[0].get("finish_reason")
        elif hasattr(obj, "choices") and obj.choices:
            return getattr(obj.choices[0], "finish_reason", None)
        return None
    except (AttributeError, KeyError, IndexError, TypeError):
        return None


@router.post("/chat")
async def llm_chat(request: LLMChatRequest, current_user: Auth0User = Depends(get_current_user)):
    handler_start = time.perf_counter()
    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e

    # Defaults
    model = request.model or DEFAULT_AGENT_LLM_MODEL
    temperature = request.temperature if request.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE
    max_tokens = request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS
    messages = _build_messages(request, current_user)
    reasoning_effort = (
        request.reasoning_effort if request.reasoning_effort is not None else DEFAULT_CHAT_REASONING_EFFORT
    )

    # Extract tenant_name from Auth0 user for multi-tenant API key management
    tenant_id = current_user.tenant_name
    model = await _resolve_request_model(
        tenant_id=tenant_id,
        model=model,
        requested_model=request.model,
        use_case="raw_llm",
    )

    # Non-streaming path
    if not request.stream:
        try:
            llm_start = time.perf_counter()
            result = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=temperature,
                stream=False,
                tools=request.tools,
                tool_choice=request.tool_choice or "auto",
                response_format=request.response_format,
                max_tokens=max_tokens,
                top_p=request.top_p,
                frequency_penalty=request.frequency_penalty,
                presence_penalty=request.presence_penalty,
                stop=request.stop,
                seed=request.seed,
                reasoning_effort=reasoning_effort,
                tenant_id=tenant_id,
                model_use_case="raw_llm",
                allow_model_policy_fallback=False,
            )
            llm_ms = (time.perf_counter() - llm_start) * 1000.0

            # Extract content robustly
            content: str | None = None
            usage: dict[str, Any] | None = None
            try:
                if hasattr(result, "choices"):
                    choice0 = result.choices[0]
                    if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                        content = choice0.message.content
                    elif hasattr(choice0, "delta") and hasattr(choice0.delta, "content"):
                        content = choice0.delta.content
                elif isinstance(result, dict):
                    choices = result.get("choices") or []
                    if choices:
                        msg = choices[0].get("message") or {}
                        content = msg.get("content") or choices[0].get("text")
            except (AttributeError, KeyError, IndexError, TypeError):
                content = None

            try:
                if hasattr(result, "usage") and result.usage:
                    usage = {
                        "prompt_tokens": getattr(result.usage, "prompt_tokens", None),
                        "completion_tokens": getattr(result.usage, "completion_tokens", None),
                        "total_tokens": getattr(result.usage, "total_tokens", None),
                    }
                elif isinstance(result, dict) and result.get("usage"):
                    usage = result.get("usage")
            except (AttributeError, KeyError, IndexError, TypeError):
                usage = None

            total_ms = (time.perf_counter() - handler_start) * 1000.0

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
        except (HTTPException, TenantBudgetExceeded, UserBudgetExceeded, TenantModelPolicyError):
            raise
        except Exception as e:
            logger.error(f"LLM non-stream call failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal error") from e

    # Streaming path
    try:
        prep_ms = (time.perf_counter() - handler_start) * 1000.0

        if not await try_acquire_sse_slot(
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
        ):
            raise HTTPException(status_code=503, detail="Server at streaming capacity")

        # Slot ownership transfers to ``create_sse_response``'s generator on
        # success. Until then any exit path (including ``BaseException``)
        # must release the slot to avoid leaks.
        slot_handed_off = False
        try:
            stream_iter = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=temperature,
                stream=True,
                tools=request.tools,
                tool_choice=request.tool_choice or "auto",
                response_format=request.response_format,
                max_tokens=max_tokens,
                top_p=request.top_p,
                frequency_penalty=request.frequency_penalty,
                presence_penalty=request.presence_penalty,
                stop=request.stop,
                seed=request.seed,
                reasoning_effort=reasoning_effort,
                tenant_id=tenant_id,
                model_use_case="raw_llm",
                allow_model_policy_fallback=False,
            )

            async def normalized_stream():
                call_id = build_call_id("llm_chat")
                ctx = ExecutionContext(call_id=call_id)
                metadata = EventMetadata(
                    icon="sparkles",
                    display_name="LLM Chat",
                    description=f"Streaming response from {model}",
                    content_type="text",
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

                except (ConnectionError, TimeoutError, ValueError, litellm.exceptions.OpenAIError) as e:
                    yield Event.error(
                        call_id=call_id,
                        error_message=str(e),
                        error_type=type(e).__name__,
                        metadata=metadata,
                        seq=ctx.next_seq(),
                    )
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

            resp = create_sse_response(normalized_stream())
            slot_handed_off = True
            with contextlib.suppress(Exception):
                resp.headers["X-Handler-Prep-ms"] = f"{prep_ms:.1f}"
            return resp
        finally:
            if not slot_handed_off:
                release_sse_slot()
    except (HTTPException, TenantBudgetExceeded, UserBudgetExceeded, TenantModelPolicyError):
        raise
    except Exception as e:
        logger.error(f"LLM stream failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# =========================
# Recommendation endpoint
# =========================


class LLMRecommendRequest(BaseModel):
    user_input: str
    candidates: list[str]
    system_prompt: str | None = None
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None


class LLMRecommendResponse(BaseModel):
    index: int
    reason: str | None = None
    model: str


@router.post("/recommend")
async def llm_recommend(request: LLMRecommendRequest, current_user: Auth0User = Depends(get_current_user)):
    if not request.candidates or len(request.candidates) < 2:
        raise HTTPException(status_code=400, detail="At least two candidates are required")

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e

    # Defaults
    model = request.model or DEFAULT_RECOMMENDER_LLM_MODEL
    temperature = request.temperature if request.temperature is not None else DEFAULT_RECOMMENDER_LLM_TEMPERATURE
    max_tokens = request.max_tokens if request.max_tokens is not None else DEFAULT_RECOMMENDER_MAX_TOKENS
    system_prompt = request.system_prompt or DEFAULT_RECOMMENDER_SYSTEM_PROMPT

    # Build messages. Provide user input and enumerate candidates with indices.
    numbered = "\n".join([f"{i}. {cand}" for i, cand in enumerate(request.candidates)])
    user_content = (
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
        model = await _resolve_request_model(
            tenant_id=current_user.tenant_name,
            model=model,
            requested_model=request.model,
            use_case="recommendation",
        )
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
            response_format=recommend_schema,
            tenant_id=current_user.tenant_name,
            model_use_case="recommendation",
            allow_model_policy_fallback=False,
        )
    except (HTTPException, TenantBudgetExceeded, UserBudgetExceeded, TenantModelPolicyError):
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Internal error") from e

    try:
        content = result.choices[0].message.content
    except (AttributeError, IndexError) as e:
        raise HTTPException(status_code=500, detail="LLM returned malformed response") from e
    if not content:
        raise HTTPException(status_code=500, detail="LLM returned empty content for recommendation")

    try:
        obj = json.loads(content)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail="LLM returned non-JSON despite schema constraint") from e

    parsed_index = obj.get("index") if isinstance(obj.get("index"), int) else None
    parsed_reason = obj.get("reason") if isinstance(obj.get("reason"), str) else None

    if parsed_index is None or not (0 <= parsed_index < len(request.candidates)):
        raise HTTPException(status_code=500, detail="LLM returned an out-of-range index")

    return JSONResponse(
        content={
            "index": parsed_index,
            "reason": parsed_reason,
            "model": model,
        }
    )


@router.post("/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_prompt(request: AutocompleteRequest, current_user: Auth0User = Depends(get_current_user)):
    """
    Generate AI-powered autocomplete suggestions for chat input.

    Provides inline completion suggestions as users type, optimized for low latency
    and concise responses. Uses a fast model (gpt-5.4-nano by default) with short
    max_tokens for quick suggestions.

    Args:
        request: Autocomplete request with partial prompt text

    Returns:
        AutocompleteResponse with completion suggestion

    Raises:
        HTTPException: If LLM service is unavailable or request fails
    """
    handler_start = time.perf_counter()

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:  # noqa: BLE001 — ServiceRegistry.get is a dict lookup; nothing user-visible can raise HTTPException here
        raise HTTPException(status_code=500, detail="LLM service unavailable") from e

    # Use requested model, fallback to default autocomplete model
    model = request.model or DEFAULT_AUTOCOMPLETE_LLM_MODEL

    # Cap max_tokens at 100 for performance, but ensure at least 50 for quality
    max_tokens = min(max(request.max_tokens, 50), 100)

    # Use autocomplete temperature (0.7 is good for creative but controlled completions)
    temperature = DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE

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

    try:
        model = await _resolve_request_model(
            tenant_id=current_user.tenant_name,
            model=model,
            requested_model=request.model,
            use_case="autocomplete",
        )
        llm_start = time.perf_counter()
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
            tenant_id=current_user.tenant_name,
            model_use_case="autocomplete",
            allow_model_policy_fallback=False,
        )
        llm_ms = (time.perf_counter() - llm_start) * 1000.0

        # Extract content
        completion: str = ""
        try:
            if hasattr(result, "choices"):
                choice0 = result.choices[0]
                if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                    completion = choice0.message.content or ""
            elif isinstance(result, dict):
                choices = result.get("choices", [])
                if choices:
                    message = choices[0].get("message", {})
                    completion = message.get("content", "")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to extract completion content: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to parse completion response") from e

        # Clean up the completion (remove leading/trailing whitespace)
        completion = completion.strip()

        handler_ms = (time.perf_counter() - handler_start) * 1000.0
        logger.debug(
            f"Autocomplete: model={model}, llm={llm_ms:.1f}ms, total={handler_ms:.1f}ms, "
            f"input_len={len(request.partial_prompt)}, completion_len={len(completion)}"
        )

        return AutocompleteResponse(completion=completion, model=model)

    except (HTTPException, TenantBudgetExceeded, UserBudgetExceeded, TenantModelPolicyError):
        raise
    except Exception as e:
        logger.error(f"Autocomplete error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Autocomplete failed") from e


# =========================
# LLM Configuration Management
# =========================


class SaveLLMConfigRequest(BaseModel):
    """Request to save a tenant LLM or external API key configuration."""

    provider: str = Field(..., description="LLM provider or external API key provider")
    api_key: str | None = Field(None, description="Optional custom API key to encrypt and store")
    model_preferences: dict | None = Field(None, description="Model preferences for different use cases")
    allowed_models: list[str] | None = Field(None, description="Provider models allowed for this BYO key")
    default_models: dict[str, str] | None = Field(
        None,
        description="Default model mapping by backend use case, e.g. chat/tool/title/enrichment",
    )


class LLMConfigResponse(BaseModel):
    """LLM configuration response"""

    uuid: str
    provider: str
    provider_type: str
    has_custom_key: bool
    model_preferences: dict | None
    allowed_models: list[str]
    default_models: dict[str, str]
    key_last_four: str | None = None
    is_active: bool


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
    default_models: dict[str, str]
    provider_options: list[APIKeyProviderOption]


class LLMKeyModeRequest(BaseModel):
    mode: Literal["platform", "byo"] = Field(..., description="Tenant LLM key mode: platform or byo")


class LLMKeyModeResponse(BaseModel):
    mode: str


class BYOModelOption(BaseModel):
    id: str
    provider: str
    name: str
    category: str
    supports_vision: bool


class BYOModelOptionsResponse(BaseModel):
    models: list[BYOModelOption]
    use_cases: list[str]


class TestAPIKeyRequest(BaseModel):
    """Request to test API key validity"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., description="LLM provider")
    api_key: str = Field(..., description="API key to test")
    models: list[str] | None = Field(None, description="Optional provider model ids to test")


def _provider_type(provider: str) -> str:
    normalized_provider = provider.strip().lower()
    if normalized_provider in SUPPORTED_PROVIDER_IDS:
        return "llm"
    if is_external_api_key_provider(normalized_provider):
        return "external"
    return "unknown"


def _api_key_provider_options() -> list[APIKeyProviderOption]:
    llm_provider_names = {
        "anthropic": "Anthropic",
        "google": "Google Gemini",
        "openai": "OpenAI",
        "xai": "xAI",
    }
    options = [
        APIKeyProviderOption(
            provider=provider,
            provider_type="llm",
            display_name=llm_provider_names.get(provider, provider),
            category="llm",
            env_vars=[],
            description="Tenant BYO LLM provider key.",
            platform_configured=False,
        )
        for provider in sorted(SUPPORTED_PROVIDER_IDS)
    ]
    for spec in get_external_api_key_provider_options():
        options.append(
            APIKeyProviderOption(
                provider=spec.id,
                provider_type="external",
                display_name=spec.display_name,
                category=spec.category,
                env_vars=list(spec.env_vars),
                description=spec.description,
                platform_configured=any((os.getenv(env_var) or "").strip() for env_var in spec.env_vars),
            )
        )
    return options


def _configuration_response(config: Any) -> LLMConfigResponse:
    provider = str(config.provider).strip().lower()
    return LLMConfigResponse(
        uuid=config.uuid,
        provider=provider,
        provider_type=_provider_type(provider),
        has_custom_key=config.key_source == "tenant" and bool(config.encrypted_api_key),
        model_preferences=config.model_preferences,
        allowed_models=list(getattr(config, "allowed_models", None) or []),
        default_models=dict(getattr(config, "default_models", None) or {}),
        key_last_four=getattr(config, "key_last_four", None),
        is_active=config.is_active,
    )


def _sanitize_provider_error(error: Exception) -> str:
    provider_error = str(error).strip()
    if not provider_error:
        return "API key validation failed"
    lowered = provider_error.lower()
    if "invalid" in lowered or "unauthorized" in lowered or "authentication" in lowered:
        return "The provider rejected this API key."
    if "timeout" in lowered or "timed out" in lowered:
        return "The provider key test timed out."
    return "API key validation failed."


def _models_to_test(models: list[str] | None, provider: str) -> list[str]:
    test_models = {
        "openai": "openai/gpt-5.4-nano",
        "anthropic": "anthropic/claude-haiku-4-5-20251101",
        "google": "gemini/gemini-2.5-flash",
        "xai": "xai/grok-4.3",
    }
    if models is None:
        default_model = test_models.get(provider)
        candidates = [default_model] if default_model else []
    else:
        if not models:
            raise ValueError("Provide at least one model to test, or omit models to use the provider default.")
        candidates = models

    supported = set(get_supported_byo_model_ids(provider))
    validated: list[str] = []
    for raw_model in candidates:
        model = raw_model
        if not model:
            raise ValueError("Model id cannot be empty.")
        if model != model.strip():
            raise ValueError("Model id cannot include leading or trailing whitespace.")
        if model not in supported or get_model_provider(model, default="") != provider:
            raise ValueError(f"Model {model!r} is not supported for provider {provider!r}.")
        if model in validated:
            raise ValueError(f"Duplicate model id: {model!r}.")
        validated.append(model)
    if len(validated) > API_KEY_TEST_MAX_MODELS:
        raise ValueError(f"Test at most {API_KEY_TEST_MAX_MODELS} models per API key check.")
    return validated


async def _test_litellm_api_key_model(*, model: str, api_key: str) -> None:
    if is_byo_embedding_model(model):
        await litellm.aembedding(
            model=model,
            input=["test"],
            api_key=api_key,
            timeout=10,
        )
        return
    await litellm.acompletion(
        model=model,
        messages=[{"role": "user", "content": "test"}],
        max_tokens=5,
        api_key=api_key,
        timeout=10,
        drop_params=True,
    )


async def _resolve_request_model(
    *,
    tenant_id: str,
    model: str,
    requested_model: str | None,
    use_case: str,
) -> str:
    resolved = await get_tenant_llm_service().resolve_model(
        tenant_id,
        model,
        use_case=use_case,
        allow_fallback=requested_model is None,
    )
    return resolved.model


@router.post("/config", response_model=LLMConfigResponse)
async def save_llm_configuration(
    request: SaveLLMConfigRequest, current_user: Auth0User = Depends(get_current_principal)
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
            provider = normalize_external_api_key_provider(request_provider)
            if request.model_preferences or request.allowed_models or request.default_models:
                raise HTTPException(
                    status_code=400,
                    detail="Model preferences can only be configured for LLM providers.",
                )
            if not request.api_key:
                raise HTTPException(
                    status_code=400,
                    detail="Provide api_key to create or update an external API key configuration.",
                )
            external_key_service = get_tenant_external_api_key_service()
            config = await external_key_service.save_tenant_key(
                tenant_id=current_user.tenant_name,
                provider=provider,
                api_key=request.api_key,
                user_id=current_user.auth0_user_id,
            )
            return _configuration_response(config)

        tenant_service = get_tenant_llm_service()
        # Check if config already exists
        configs = await tenant_service.get_tenant_configurations(current_user.tenant_name)
        existing = None
        for config in configs:
            config_provider = str(getattr(config, "provider", "")).strip().lower()
            if config_provider == request.provider.strip().lower():
                existing = config
                break

        if request.api_key:
            # Save or update with tenant API key
            config = await tenant_service.save_tenant_key(
                tenant_id=current_user.tenant_name,
                provider=request.provider,
                api_key=request.api_key,
                user_id=current_user.auth0_user_id,
                model_preferences=request.model_preferences,
                allowed_models=request.allowed_models,
                default_models=request.default_models,
            )
        elif existing:
            # Update model preferences only (no API key change)
            config = await tenant_service.update_model_preferences(
                tenant_id=current_user.tenant_name,
                provider=request.provider,
                model_preferences=request.model_preferences,
                user_id=current_user.auth0_user_id,
                allowed_models=request.allowed_models,
                default_models=request.default_models,
            )
        else:
            # No config exists and no API key provided - can't create without key
            raise HTTPException(
                status_code=400,
                detail="Cannot create configuration without API key. Provide api_key to create new configuration.",
            )

        return _configuration_response(config)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to save LLM configuration: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save configuration") from e


@router.get("/config", response_model=LLMConfigListResponse)
async def get_llm_configurations(current_user: Auth0User = Depends(get_current_principal)):
    """
    Get all active LLM and external API key configurations for the current tenant.

    Returns:
        List of API key configurations (API keys are not returned, only metadata)
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    tenant_service = get_tenant_llm_service()

    try:
        configs = await tenant_service.get_tenant_configurations(current_user.tenant_name)
        policy = await tenant_service.get_model_policy(current_user.tenant_name)
        return LLMConfigListResponse(
            mode=policy.mode,
            configurations=[_configuration_response(config) for config in configs],
            allowed_models=sorted(policy.allowed_models),
            default_models=policy.default_models,
            provider_options=_api_key_provider_options(),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get LLM configurations: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get configurations") from e


@router.put("/config/mode", response_model=LLMKeyModeResponse)
async def set_llm_key_mode(request: LLMKeyModeRequest, current_user: Auth0User = Depends(get_current_principal)):
    """Switch the tenant between platform keys and encrypted BYO keys."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    try:
        mode = await get_tenant_llm_service().set_llm_key_mode(
            current_user.tenant_name,
            request.mode,
            updated_by=current_user.auth0_user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return LLMKeyModeResponse(mode=mode)


@router.get("/config/model-options", response_model=BYOModelOptionsResponse)
async def get_llm_model_options(current_user: Auth0User = Depends(get_current_principal)):
    """Return model ids admins can include in the tenant BYO policy."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    from framework.services.tenant_llm_service import DEFAULT_MODELS_BY_USE_CASE

    options: list[BYOModelOption] = []
    for model_id in get_supported_byo_model_ids():
        provider = get_model_provider(model_id, default="unknown")
        spec = get_model_spec(model_id)
        options.append(
            BYOModelOption(
                id=model_id,
                provider=provider,
                name=spec.name if spec else model_id.split("/", 1)[-1],
                category=byo_model_category(model_id),
                supports_vision=supports_vision(model_id),
            )
        )
    return BYOModelOptionsResponse(
        models=options,
        use_cases=sorted(use_case for use_case, default_model in DEFAULT_MODELS_BY_USE_CASE.items() if default_model),
    )


@router.post("/config/test-key")
async def test_api_key(request: TestAPIKeyRequest, current_user: Auth0User = Depends(get_current_principal)):
    """
    Test if an API key is valid for a specific provider.

    Uses LiteLLM to make a minimal API call to verify the key works before storing it.

    Args:
        request: Provider and API key to test
        current_user: Authenticated user

    Returns:
        {"valid": bool, "error": str | None}
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")

    provider = request.provider.strip().lower()
    api_key = request.api_key.strip()
    if not api_key:
        return {"valid": False, "error": "API key cannot be empty."}
    try:
        test_models = _models_to_test(request.models, provider)
    except ValueError as e:
        return {"valid": False, "error": str(e)}

    if not test_models:
        return {"valid": False, "error": f"Provider '{provider}' not supported"}

    try:
        # Heal a stale shared httpx — this endpoint bypasses
        # ``LiteLLMService.create_chat_completion`` (which has its own
        # heal) and goes straight to ``litellm.acompletion``, so we
        # need to install/refresh the shared client here too.
        install_shared_http_client(litellm)
        for test_model in test_models:
            await _test_litellm_api_key_model(model=test_model, api_key=api_key)
        return {"valid": True, "error": None}
    except (ConnectionError, TimeoutError, ValueError, litellm.exceptions.OpenAIError) as e:
        logger.debug(f"API key test failed for {provider}: {type(e).__name__}")
        return {"valid": False, "error": _sanitize_provider_error(e)}


@router.delete("/config/{config_uuid}", response_model=SuccessResponse)
async def delete_llm_configuration(config_uuid: str, current_user: Auth0User = Depends(get_current_principal)):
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
            tenant_id=current_user.tenant_name, config_uuid=config_uuid, user_id=current_user.auth0_user_id
        )

        if not success:
            raise HTTPException(status_code=404, detail="Configuration not found")

        get_tenant_external_api_key_service().invalidate_tenant_cache(current_user.tenant_name)
        return SuccessResponse(success=True)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to delete LLM configuration: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete configuration") from e


@internal_router.get("/config/resolve-key/{provider}")
async def resolve_llm_api_key(provider: str, current_user: Auth0User = Depends(get_current_principal)):
    """Resolve the effective API key for a provider inside the current tenant scope."""
    require_scoped_machine_principal(
        current_user,
        required_scope=MACHINE_LLM_KEY_RESOLVE_SCOPE,
        detail="This endpoint requires a machine principal.",
    )

    try:
        normalized_provider = provider.strip().lower()
        if is_external_api_key_provider(normalized_provider):
            api_key = await get_tenant_external_api_key_service().resolve_api_key(
                current_user.tenant_name, normalized_provider
            )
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
