import contextlib
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from framework.middleware.auth0_middleware import Auth0User, get_current_user

from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_AGENT_LLM_TEMPERATURE,
    DEFAULT_AGENT_MAX_TOKENS,
    DEFAULT_AUTOCOMPLETE_LLM_MODEL,
    DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE,
    DEFAULT_AUTOCOMPLETE_MAX_TOKENS,
    DEFAULT_CHAT_REASONING_EFFORT,
    DEFAULT_RECOMMENDER_LLM_MODEL,
    DEFAULT_RECOMMENDER_LLM_TEMPERATURE,
    DEFAULT_RECOMMENDER_MAX_TOKENS,
    DEFAULT_RECOMMENDER_SYSTEM_PROMPT,
)
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.utils.sse import create_sse_response

# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/llm",
    tags=["llm"],
    dependencies=[Depends(get_current_user)]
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
    reasoning_effort: str | None = None  # e.g., "minimal" | "low" | "medium" | "high"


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


def _build_messages(req: LLMChatRequest) -> list[dict[str, Any]]:
    if req.messages and isinstance(req.messages, list) and len(req.messages) > 0:
        return req.messages
    if not req.prompt:
        raise HTTPException(status_code=400, detail="Either 'messages' or 'prompt' must be provided")
    messages: list[dict[str, Any]] = []
    if req.system_prompt:
        messages.append({"role": "system", "content": req.system_prompt})
    messages.append({"role": "user", "content": req.prompt})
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
    except Exception:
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
    except Exception:
        return None


@router.post("/chat")
async def llm_chat(
    request: LLMChatRequest,
    current_user: Auth0User = Depends(get_current_user)
):
    handler_start = time.perf_counter()
    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM service unavailable: {e}") from e

    # Defaults
    model = request.model or DEFAULT_AGENT_LLM_MODEL
    temperature = request.temperature if request.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE
    max_tokens = request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS
    messages = _build_messages(request)
    reasoning_effort = (
        request.reasoning_effort if request.reasoning_effort is not None else DEFAULT_CHAT_REASONING_EFFORT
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
            except Exception:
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
            except Exception:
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
        except Exception as e:
            logger.error(f"LLM non-stream call failed: {e}")
            raise HTTPException(status_code=500, detail=str(e)) from e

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
        )

        async def normalized_stream():
            llm_start = time.perf_counter()
            first_logged = False
            try:
                async for chunk in stream_iter:
                    if not first_logged:
                        try:
                            ttft_ms = (time.perf_counter() - llm_start) * 1000.0
                            logger.info(f"[Latency] /llm/chat TTFT_ms={ttft_ms:.1f} model={model}")
                        except Exception:
                            pass
                        first_logged = True
                    content_delta = _extract_chunk_content(chunk)

                    data = {
                        "model": model,
                        "delta": content_delta,
                        "finish_reason": _extract_finish_reason(chunk),
                    }

                    yield data
            except Exception as e:
                # Surface a simple error payload; SSE utility will wrap it
                yield {"error": str(e)}
            finally:
                try:
                    total_ms = (time.perf_counter() - llm_start) * 1000.0
                    logger.info(f"[Latency] /llm/chat StreamTotal_ms={total_ms:.1f} model={model}")
                except Exception:
                    pass

        resp = create_sse_response(normalized_stream())
        with contextlib.suppress(Exception):
            resp.headers["X-Handler-Prep-ms"] = f"{prep_ms:.1f}"
        return resp
    except Exception as e:
        logger.error(f"LLM stream failed: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
async def llm_recommend(
    request: LLMRecommendRequest,
    current_user: Auth0User = Depends(get_current_user)
):
    if not request.candidates or len(request.candidates) < 2:
        raise HTTPException(status_code=400, detail="At least two candidates are required")

    try:
        llm_service = ServiceRegistry.get("llm_service")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM service unavailable: {e}") from e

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

    try:
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    # Extract content
    content: str | None = None
    try:
        if hasattr(result, "choices") and result.choices:
            choice0 = result.choices[0]
            if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                content = choice0.message.content
        elif isinstance(result, dict):
            choices = result.get("choices") or []
            if choices:
                msg = choices[0].get("message") or {}
                content = msg.get("content") or choices[0].get("text")
    except Exception:
        content = None

    if not content:
        raise HTTPException(status_code=500, detail="LLM returned empty content for recommendation")

    # Parse JSON {"index": number, "reason": string}
    import json

    parsed_index: int | None = None
    parsed_reason: str | None = None
    try:
        # Find first JSON object in content if wrapped in text
        start = content.find("{")
        end = content.rfind("}")
        obj_text = content[start : end + 1] if start != -1 and end != -1 else content
        obj = json.loads(obj_text)
        idx = obj.get("index")
        if isinstance(idx, int):
            parsed_index = idx
        elif isinstance(idx, str) and idx.isdigit():
            parsed_index = int(idx)
        parsed_reason = obj.get("reason") if isinstance(obj.get("reason"), str) else None
    except Exception:
        # Fallback: try to extract a leading integer
        try:
            import re

            m = re.search(r"\b(\d+)\b", content)
            if m:
                parsed_index = int(m.group(1))
        except Exception:
            pass

    if parsed_index is None or not (0 <= parsed_index < len(request.candidates)):
        raise HTTPException(status_code=500, detail="Failed to parse a valid index from LLM output")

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
async def get_cache_stats(
    current_user: Auth0User = Depends(get_current_user)
):
    """Get comprehensive cache statistics for monitoring performance."""
    try:
        llm_service = ServiceRegistry.get("llm_service")

        if hasattr(llm_service, "get_cache_stats"):
            stats = llm_service.get_cache_stats()
            return JSONResponse(content=stats)
        else:
            return JSONResponse(content={"error": "LLM service does not support caching"})

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get cache stats: {e}")


@router.post("/cache/clear")
async def clear_cache(
    current_user: Auth0User = Depends(get_current_user)
):
    """Clear all cached responses to free memory and reset cache state."""
    try:
        llm_service = ServiceRegistry.get("llm_service")

        if hasattr(llm_service, "response_cache") and llm_service.response_cache:
            llm_service.response_cache.clear()
            return JSONResponse(content={"message": "Response cache cleared successfully"})
        else:
            return JSONResponse(content={"message": "Response caching not enabled"})

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear cache: {e}")


@router.post("/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_prompt(
    request: AutocompleteRequest,
    current_user: Auth0User = Depends(get_current_user)
):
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM service unavailable: {e}") from e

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

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": request.partial_prompt}
    ]

    try:
        llm_start = time.perf_counter()
        result = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            max_tokens=max_tokens,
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
        except Exception as e:
            logger.error(f"Failed to extract completion content: {e}")
            raise HTTPException(status_code=500, detail="Failed to parse completion response")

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
        logger.error(f"Autocomplete error: {e}")
        raise HTTPException(status_code=500, detail=f"Autocomplete failed: {e}")
