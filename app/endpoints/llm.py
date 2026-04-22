# pyright: reportArgumentType=false
import contextlib
import json
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
import litellm
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import require_machine_principal, require_user_principal
from app.endpoints.shared import SuccessResponse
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
from framework.database.connection import get_database
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.services import ServiceRegistry
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.utils.kwargs_utils import build_call_id
from framework.utils.sse import create_sse_response

# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/llm",
    tags=["llm"],
)
internal_router = APIRouter(
    prefix="/internal/llm",
    tags=["llm"],
)
logger = get_logger()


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
    display_name = (getattr(current_user, "name", None) or "").strip()
    if not display_name:
        display_name = (getattr(current_user, "email", None) or "").strip()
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
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"LLM non-stream call failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal error") from e

    # Streaming path
    try:
        prep_ms = (time.perf_counter() - handler_start) * 1000.0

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

            # Emit START event
            yield Event.start(
                call_id=call_id,
                name="llm_chat",
                role=ExecutionType.TOOL,
                input={"model": model, "message_count": len(messages)},
                metadata=metadata,
                seq=ctx.next_seq(),
            )

            llm_start = time.perf_counter()
            first_logged = False
            accumulated_content = ""
            finish_reason = None

            try:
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
        with contextlib.suppress(Exception):
            resp.headers["X-Handler-Prep-ms"] = f"{prep_ms:.1f}"
        return resp
    except HTTPException:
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
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
            response_format=recommend_schema,
            tenant_id=current_user.tenant_name,
        )
    except HTTPException:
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


# =========================
# Cache Management Endpoints
# =========================


@router.get("/cache/stats")
async def get_cache_stats(current_user: Auth0User = Depends(get_current_user)):
    """Get comprehensive cache statistics for monitoring performance."""
    try:
        llm_service = ServiceRegistry.get("llm_service")

        if hasattr(llm_service, "get_cache_stats"):
            stats = llm_service.get_cache_stats()
            return JSONResponse(content=stats)
        else:
            return JSONResponse(content={"error": "LLM service does not support caching"})

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to get cache stats") from e


@router.post("/cache/clear")
async def clear_cache(current_user: Auth0User = Depends(get_current_user)):
    """Clear all cached responses to free memory and reset cache state."""
    try:
        llm_service = ServiceRegistry.get("llm_service")

        if hasattr(llm_service, "response_cache") and llm_service.response_cache:
            llm_service.response_cache.clear()
            return JSONResponse(content={"message": "Response cache cleared successfully"})
        else:
            return JSONResponse(content={"message": "Response caching not enabled"})

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to clear cache") from e


@router.post("/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_prompt(request: AutocompleteRequest, current_user: Auth0User = Depends(get_current_user)):
    """
    Generate AI-powered autocomplete suggestions for chat input.

    Provides inline completion suggestions as users type, optimized for low latency
    and concise responses. Uses a fast model (gpt-5-nano by default) with short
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
        llm_start = time.perf_counter()
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
            tenant_id=current_user.tenant_name,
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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Autocomplete error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Autocomplete failed") from e


# =========================
# LLM Configuration Management
# =========================


class SaveLLMConfigRequest(BaseModel):
    """Request to save tenant LLM configuration"""

    provider: str = Field(..., description="LLM provider (openai, anthropic, google, xai)")
    api_key: str | None = Field(None, description="Optional custom API key to encrypt and store")
    model_preferences: dict | None = Field(None, description="Model preferences for different use cases")


class LLMConfigResponse(BaseModel):
    """LLM configuration response"""

    uuid: str
    provider: str
    has_custom_key: bool
    model_preferences: dict | None
    is_active: bool


class TestAPIKeyRequest(BaseModel):
    """Request to test API key validity"""

    provider: str = Field(..., description="LLM provider")
    api_key: str = Field(..., description="API key to test")


@router.post("/config", response_model=LLMConfigResponse)
async def save_llm_configuration(
    request: SaveLLMConfigRequest, current_user: Auth0User = Depends(get_current_principal)
):
    """
    Save or update tenant LLM configuration with optional custom API key.

    This endpoint allows tenants to:
    - Provide their own API keys (encrypted and stored securely)
    - Set model preferences for different use cases
    - Configure rate limits

    Args:
        request: Configuration data including provider and optional API key
        current_user: Authenticated user

    Returns:
        LLMConfigResponse with configuration details
    """
    require_user_principal(current_user, detail="This endpoint requires a user principal.")
    tenant_service = get_tenant_llm_service()

    try:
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
            )
        elif existing:
            # Update model preferences only (no API key change)
            db = await get_database()
            async with db.async_session_factory() as session:
                existing.model_preferences = request.model_preferences
                existing.updated_by_user_id = current_user.auth0_user_id
                await session.commit()
                await session.refresh(existing)
                config = existing
        else:
            # No config exists and no API key provided - can't create without key
            raise HTTPException(
                status_code=400,
                detail="Cannot create configuration without API key. Provide api_key to create new configuration.",
            )

        return LLMConfigResponse(
            uuid=config.uuid,
            provider=config.provider,
            has_custom_key=config.key_source == "tenant",
            model_preferences=config.model_preferences,
            is_active=config.is_active,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to save LLM configuration: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save configuration") from e


@router.get("/config")
async def get_llm_configurations(current_user: Auth0User = Depends(get_current_principal)):
    """
    Get all active LLM configurations for the current tenant.

    Returns:
        List of LLM configurations (API keys are not returned, only metadata)
    """
    require_user_principal(current_user, detail="This endpoint requires a user principal.")
    tenant_service = get_tenant_llm_service()

    try:
        configs = await tenant_service.get_tenant_configurations(current_user.tenant_name)

        return [
            {
                "uuid": c.uuid,
                "provider": c.provider,
                "has_custom_key": c.key_source == "tenant",
                "model_preferences": c.model_preferences,
                "is_active": c.is_active,
            }
            for c in configs
        ]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get LLM configurations: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get configurations") from e


@router.post("/config/test-key")
async def test_api_key(request: TestAPIKeyRequest, current_user: Auth0User = Depends(get_current_user)):
    """
    Test if an API key is valid for a specific provider.

    Uses LiteLLM to make a minimal API call to verify the key works before storing it.

    Args:
        request: Provider and API key to test
        current_user: Authenticated user

    Returns:
        {"valid": bool, "error": str | None}
    """
    # Map provider to a test model
    test_models = {
        "openai": "openai/gpt-5.4-nano",
        "anthropic": "anthropic/claude-haiku-4-5-20251101",
        "google": "google/gemini-2.5-flash",
        "xai": "xai/grok-3",
    }

    test_model = test_models.get(request.provider.lower())
    if not test_model:
        return {"valid": False, "error": f"Provider '{request.provider}' not supported"}

    try:
        # Make minimal test call via LiteLLM
        await litellm.acompletion(
            model=test_model,
            messages=[{"role": "user", "content": "test"}],
            max_tokens=5,
            api_key=request.api_key,
            timeout=10,  # Short timeout for testing
        )
        return {"valid": True, "error": None}
    except (ConnectionError, TimeoutError, ValueError, litellm.exceptions.OpenAIError) as e:
        logger.debug(f"API key test failed for {request.provider}: {e}")
        return {"valid": False, "error": str(e)}


@router.delete("/config/{config_uuid}", response_model=SuccessResponse)
async def delete_llm_configuration(config_uuid: str, current_user: Auth0User = Depends(get_current_principal)):
    """
    Delete (soft delete) a tenant LLM configuration.

    Args:
        config_uuid: UUID of configuration to delete
        current_user: Authenticated user

    Returns:
        {"success": bool}
    """
    require_user_principal(current_user, detail="This endpoint requires a user principal.")
    tenant_service = get_tenant_llm_service()

    try:
        success = await tenant_service.delete_tenant_key(
            tenant_id=current_user.tenant_name, config_uuid=config_uuid, user_id=current_user.auth0_user_id
        )

        if not success:
            raise HTTPException(status_code=404, detail="Configuration not found")

        return SuccessResponse(success=True)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete LLM configuration: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete configuration") from e


@internal_router.get("/config/resolve-key/{provider}")
async def resolve_llm_api_key(provider: str, current_user: Auth0User = Depends(get_current_principal)):
    """Resolve the effective API key for a provider inside the current tenant scope."""
    require_machine_principal(current_user, detail="This endpoint requires a machine principal.")
    tenant_service = get_tenant_llm_service()

    try:
        api_key = await tenant_service.get_api_key(current_user.tenant_name, provider.lower())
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
