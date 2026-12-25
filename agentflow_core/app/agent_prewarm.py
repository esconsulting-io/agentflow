"""Warm provider caches for an authenticated agent."""

import asyncio
import hashlib
import json
from typing import Literal, cast

from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest
from typing_extensions import TypedDict

from agentflow_core.agents.prompt_composition import load_prompt_configs
from agentflow_core.app.agent_start_service import _bind_authenticated_request_context, _load_authenticated_agent
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal_any,
)
from agentflow_core.app.endpoints.shared import logger
from agentflow_core.budget import BudgetContext
from agentflow_core.context.tool_context import get_tenant_id, set_is_tenant_admin
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import agent_turn_reasoning, cheapest_supported_reasoning
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.llm.utils import extract_provider
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name
from agentflow_core.prompts.block_selection import registered_prompt_block_overrides
from agentflow_core.prompts.db_blocks import load_db_prompt_blocks
from agentflow_core.settings.run_preferences import load_run_memory_capabilities
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.loop_local import LoopLocal
from agentflow_core.utils.redis_pool import get_shared_redis, redis_key_segment

# Smallest output budget the OpenAI Responses API accepts (``max_output_tokens``
# floor). max_tokens=0 — the Anthropic prefill knob — is rejected by OpenAI, but
# the automatic prefix cache is written regardless of output size, so the warm
# request only needs the minimum valid budget. The request returns ``incomplete``
# (no useful output); we never read it.
_OPENAI_PREWARM_MAX_OUTPUT_TOKENS = 16
# A warm's prefix stays cached for at least the shortest lifetime either
# supported provider offers (Anthropic's 5m TTL, OpenAI's 5-10 min in-memory
# retention), so a repeat warm inside 90% of that window only bills the prefix
# again. Every provider hit also refreshes that lifetime.
_PREWARM_CLAIM_SECONDS = 270
# Limit speculative backend preparation independently of real chat admission.
_PREWARM_PREPARATION_LIMIT = 2
_prewarm_preparation_gates: LoopLocal[asyncio.Semaphore] = LoopLocal(
    lambda: asyncio.Semaphore(_PREWARM_PREPARATION_LIMIT)
)


async def _build_prewarm_request_context(
    *,
    user_id: str,
    agent_name: str,
    owner_agent_id: str | None,
    budget_context: BudgetContext | None,
    memory_enabled: bool,
    chat_search_enabled: bool = False,
) -> RuntimeContext:
    """Build the request context that produces the agent-static cacheable prefix.

    Only the stable system/tool prefix inputs are populated: the user's effective
    memory capability, prompt configuration and the tenant's registered prompt-block overrides. Per-user
    session context (identity, personalization) and per-turn request-scoped blocks
    (datetime, page, selection) are deliberately left unset — they land *after*
    the cache breakpoint, so excluding them keeps the warmed prefix byte-identical
    to the real turn's cacheable region without fragmenting the cache per user or
    per navigation.
    """
    # The warm issues a real provider attempt, so it needs the same trusted
    # budget context the turn it is warming for would carry. Without it the
    # attempt is refused for lack of one and the cache is never warmed.
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        budget_context=budget_context,
        memory_enabled=memory_enabled,
        chat_search_enabled=chat_search_enabled,
    )
    prompt_configs = await load_prompt_configs(user_id)
    if prompt_configs:
        request_context.prompt_configs = prompt_configs
    db_prompt_blocks = await load_db_prompt_blocks(
        agent_name,
        owner_agent_id=owner_agent_id,
        include_unavailable=True,
        include_all_dynamic_overrides=False,
    )
    request_context.set_db_prompt_block_rows(db_prompt_blocks)
    prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
    if prompt_block_overrides:
        request_context.set_prompt_block_overrides(prompt_block_overrides)
    return request_context


class PrewarmResponse(TypedDict):
    status: Literal["scheduled", "warm"]
    model: str


async def prewarm_agent_cache(
    *,
    id: str,
    current_user: AuthenticatedPrincipal,
    http_request: StarletteRequest | None = None,
    credentials: HTTPAuthorizationCredentials | None = None,
) -> PrewarmResponse:
    """Pre-warm the provider prompt cache for an agent's stable prefix.

    Fired fire-and-forget by the SPA on chat-input focus. Assembles the *same*
    system message + tool definitions a real chat turn produces for this
    agent/tenant (via the agent's own prompt + tool builders) and schedules one
    near-empty completion that writes the cacheable prefix to the provider cache.
    When the user's first real message arrives moments later it reads the warm
    cache instead of cold-processing the prefix, cutting first-token latency.

    The provider prefill is the multi-second cold cost this feature moves off the
    critical path, so the warm call is scheduled as a background task and the
    request returns ``202 Accepted`` immediately — it never holds the connection
    open for the prefill. Authentication, agent load, model resolution, prefix
    assembly, and the provider-support check all run synchronously so a
    misconfigured request still fails loud to the caller; only the LLM call is
    backgrounded. Warm failures are logged by ``fire_and_forget`` and never
    surfaced to the client (the SPA does not consume the warm result).

    The SPA warms once per agent and conversation, so a new chat warms twice and
    every opened conversation warms again. With Redis configured, a warm first
    claims its exact prefix (tenant, agent, model, messages, tools) for
    ``_PREWARM_CLAIM_SECONDS``; a warm that finds the claim held returns
    ``{"status": "warm"}`` without a provider call. Without Redis every warm is
    sent.
    """
    require_user_or_scoped_machine_principal_any(
        current_user,
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE,),
        detail="Machine token is missing required scope for agent chat execution.",
    )
    async with _prewarm_preparation_gates.get():
        return await _prewarm_agent_cache_impl(
            http_request=http_request, id=id, current_user=current_user, credentials=credentials
        )


async def _prewarm_agent_cache_impl(
    *,
    http_request: StarletteRequest | None,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> PrewarmResponse:
    current_user = await get_execution_principal(http_request, current_user)
    _bind_authenticated_request_context(current_user, credentials)
    agent, is_tenant_admin = await _load_authenticated_agent(current_user, id)
    set_is_tenant_admin(is_tenant_admin)
    agent._ensure_initialized()
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    # Warm the configured agent model used by the first turn.
    # The authenticated request context above binds the tenant before prewarming.
    tenant_id = cast(str, get_tenant_id())
    resolved = await resolve_tenant_model(
        tenant_id,
        agent.config.llm_config.get("model"),
        task=f"agent '{agent.name}'",
        principal=current_user,
        allow_fallback=True,
    )
    target_model = resolved.model
    provider = extract_provider(target_model, default=None)
    if provider not in {"anthropic", "openai"}:
        # Fail loud — no silent fallback. A provider we haven't validated a warm
        # parameterization for would either error opaquely or warm nothing.
        raise ApiError(
            400,
            ErrorCode.PREWARM_UNSUPPORTED,
            f"Prompt-cache pre-warming is not supported for provider '{provider}' (model '{target_model}').",
        )

    request_context = await _build_prewarm_request_context(
        user_id=current_user.user_id,
        agent_name=agent.name,
        owner_agent_id=agent._db_agent_id,
        budget_context=current_user.runtime_budget_context,
        **await load_run_memory_capabilities(current_user.user_id, current_user),
    )
    await agent.bind_runtime_artifact_types(request_context)
    system_messages = agent._build_system_messages(request_context=request_context)
    tools = agent._resolve_selected_tool_definitions(None, request_context=request_context)
    # The single user message sits after the cache breakpoint; its content is
    # irrelevant to the warmed prefix. Any non-whitespace placeholder works.
    warm_messages = [*system_messages, {"role": "user", "content": "."}]
    temperature = agent.config.llm_config.get("temperature")
    target_spec = get_model_spec(target_model)
    if provider == "anthropic" and target_spec is not None and target_spec.thinking_mechanism == "adaptive":
        # Adaptive-thinking models key the tools+system cache on the thinking
        # effort, so a warm at any other effort writes a cache the real turn
        # never reads. Warm with the reasoning the agent's turn will send: its
        # configured intent, else the effective model's catalog default. A
        # per-message composer override still misses this warm.
        warm_reasoning = agent_turn_reasoning(agent.config.llm_config, target_model)
    else:
        # Anthropic budget-thinking models keep the tools+system cache across
        # thinking changes but reject thinking with ``max_tokens=0``, so they
        # warm without it. OpenAI warms with the cheapest intent too.
        warm_reasoning = cheapest_supported_reasoning(target_spec)

    redis_client = await get_shared_redis()
    if redis_client is not None:
        prefix = json.dumps(
            [
                agent.name,
                target_model,
                warm_reasoning.model_dump(mode="json") if warm_reasoning is not None else None,
                warm_messages,
                tools,
            ],
            separators=(",", ":"),
        )
        digest = hashlib.blake2b(prefix.encode("utf-8"), digest_size=16).hexdigest()
        claimed = await redis_client.set(
            f"agentflow_prompt_cache_prewarm:{redis_key_segment(tenant_id)}:{digest}",
            "1",
            nx=True,
            ex=_PREWARM_CLAIM_SECONDS,
        )
        if not claimed:
            logger.info(
                f"Prompt-cache pre-warm skipped for {agent.name}: prefix already warm",
                event="prompt_cache_prewarm.skipped_warm",
                data={"agent": agent.name, "model": target_model},
            )
            return {"status": "warm", "model": target_model}

    if provider == "anthropic":
        # max_tokens=0 prefills and writes the system+tools cache, returning
        # empty content. Anthropic's cache is content-addressed; the reasoning
        # intent was chosen above to match the cache the real turn reads.
        warm_coro = agent.llm_service.create_chat_completion(
            messages=warm_messages,
            model=target_model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice="auto",
            max_tokens=0,
            reasoning=warm_reasoning,
            tenant_id=tenant_id,
            context=request_context,
            _resolved_model=resolved,
        )
    else:
        # OpenAI goes through the Responses API on the real chat path, so the
        # warm must too — the Responses-API prefix differs from the
        # chat-completions one and writes a separate cache. The prompt cache key
        # is scoped by tenant/model/agent, matching the real turn's prefix.
        warm_coro = agent.llm_service.create_response(
            messages=warm_messages,
            model=target_model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice="auto",
            max_tokens=_OPENAI_PREWARM_MAX_OUTPUT_TOKENS,
            # The cheapest intent the model accepts, never a provider default.
            # A 16-token output cap has no room for hidden reasoning.
            reasoning=warm_reasoning,
            tenant_id=tenant_id,
            context=request_context,
        )

    # Background the prefill (bounded by the LLM service's request timeout) and
    # return immediately — the warm must never hold the HTTP request open for
    # the cold prefill it exists to hide. ``fire_and_forget`` keeps a strong task
    # reference and logs any failure.
    fire_and_forget(warm_coro, description=f"prompt_cache_prewarm:{agent.name}:{target_model}")
    return {"status": "scheduled", "model": target_model}
