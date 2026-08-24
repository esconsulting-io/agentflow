"""Prompt-cache subsystem for the LiteLLM service.

Cohesive home for everything AgentFlow does to exploit provider prompt
caching on an LLM request, extracted from ``litellm_service`` so that file
stays focused on dispatch/streaming/accounting:

- **Anthropic cache breakpoints.** ``cache_control`` markers on the longest
  stable prefixes — system prompt (``_apply_anthropic_prompt_cache``, honouring
  the cross-user / tenant-static ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar),
  tool definitions (``_apply_anthropic_tool_cache``), and prior conversation
  history with an intermediate lookback anchor when the system prompt has not
  already spent the spare breakpoint (``_apply_anthropic_history_cache``).
  Anthropic allows at most four breakpoints per request.
- **OpenAI prompt_cache_key.** ``_openai_prompt_cache_key`` derives the stable
  routing key OpenAI uses for its automatic prompt cache.
- **TTL.** ``_effective_anthropic_cache_ttl`` / ``_cache_control_marker`` resolve
  the per-breakpoint 5m vs 1h ephemeral marker from ``ANTHROPIC_CACHE_TTL``.
- **Cost pricing.** ``_cache_write_ttl_for_pricing`` reports the cache-write TTL
  that affects Anthropic billing.
- **Metrics.** ``_emit_anthropic_cache_metric`` emits bounded-cardinality
  hit/miss/partial counters per response.

This module never imports from ``litellm_service`` — the dependency runs one
way (``litellm_service`` imports the apply/key/pricing/metric helpers it calls)
so there is no import cycle. The role predicates ``_is_message_user_role`` /
``_is_message_tool_role`` live here because they are used solely by the cache
history walk.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from typing import Any, Mapping, Sequence

from framework.llm.model_registry import get_model_provider, get_model_spec
from framework.llm.utils import extract_provider
from framework.models.enums import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY,
    normalize_role,
)

# Providers whose LiteLLM adapter hoists system/developer messages into a
# single provider system prefix, losing their authored position in the message
# list. Anthropic's Messages API and Bedrock's Converse API both do.
_ORDERED_SYSTEM_PREFIX_PROVIDERS = frozenset({"anthropic", "bedrock"})


def _supports_anthropic_prompt_cache(model_name: str | None) -> bool:
    """Return True when the target model should honour Anthropic prompt caching.

    Direct Anthropic models all accept ``cache_control`` markers. Bedrock
    serves Claude through the Converse API, where LiteLLM converts the
    markers to ``cachePoint`` blocks — but AWS enables prompt caching per
    model, so Bedrock models are gated on registry data
    (``ModelSpec.supports_prompt_caching``).
    """
    if not isinstance(model_name, str):
        return False
    provider = extract_provider(model_name, default=None)
    if provider == "anthropic":
        return True
    if provider == "bedrock":
        spec = get_model_spec(model_name)
        if spec is None:
            return False
        return spec.supports_prompt_caching
    return False


def _anthropic_model_family(model: str) -> str:
    """Coarsen an Anthropic model identifier to a bounded-cardinality family.

    DataDog custom metric tag cardinality is billed per unique value. The
    full Anthropic model string embeds a date suffix
    (``claude-sonnet-4-5-20250929``), which rolls over on every model
    release and fragments the dashboard. Bucket to ``haiku`` / ``sonnet``
    / ``opus`` so hit-rate stays comparable across model upgrades, with
    ``other`` as a catch-all for unrecognised names.
    """
    lowered = model.lower()
    if "haiku" in lowered:
        return "haiku"
    if "sonnet" in lowered:
        return "sonnet"
    if "opus" in lowered:
        return "opus"
    return "other"


def _emit_anthropic_cache_metric(
    model: str,
    cache_read_tokens: int,
    cache_creation_tokens: int,
) -> None:
    """Emit Anthropic prompt-cache hit/miss/partial metrics for one response.

    Two counters: ``anthropic_prompt_cache{event}`` (one per response)
    and ``anthropic_prompt_cache.tokens{kind}`` (value-bearing token
    totals, emitted only when non-zero). Tag cardinality is bounded —
    no tenant tag, deliberately, to keep DataDog billing in check;
    per-tenant hit-rate lives on LLM span attributes instead. Both
    paths go through never-raise wrappers so a metrics outage can't
    propagate into the LLM request.
    """
    from framework.observability.metrics import MetricsClient, safe_increment

    if cache_read_tokens > 0 and cache_creation_tokens > 0:
        event = "partial"
    elif cache_read_tokens > 0:
        event = "hit"
    else:
        event = "miss"

    family = _anthropic_model_family(model)
    safe_increment(
        "anthropic_prompt_cache",
        tags=[f"event:{event}", f"model:{family}"],
    )

    # safe_increment is value=1; for value-bearing tokens use
    # MetricsClient.increment directly with a suppress() wrapper.
    if cache_read_tokens > 0:
        with contextlib.suppress(Exception):
            MetricsClient.get().increment(
                "anthropic_prompt_cache.tokens",
                value=cache_read_tokens,
                tags=["kind:read_tokens", f"model:{family}"],
            )
    if cache_creation_tokens > 0:
        with contextlib.suppress(Exception):
            MetricsClient.get().increment(
                "anthropic_prompt_cache.tokens",
                value=cache_creation_tokens,
                tags=["kind:creation_tokens", f"model:{family}"],
            )


# Anthropic prompt-cache TTL defaults by breakpoint:
#
# * stable, tenant-shareable prefixes (system prompt and tool schemas) default
#   to 1h so interactive pauses longer than 5 minutes still reuse the expensive
#   static prefill;
# * sliding conversation-history breakpoints default to 5m because their write
#   position churns per conversation turn and is rarely tenant-shareable.
#
# ANTHROPIC_CACHE_TTL remains a static-prefix deployment override for
# experiments/rollback. ANTHROPIC_HISTORY_CACHE_TTL exists only for explicit
# history-breakpoint experiments; the legacy env no longer lengthens the
# sliding breakpoints by accident.
_VALID_ANTHROPIC_CACHE_TTLS: frozenset[str] = frozenset({"5m", "1h"})
_DEFAULT_STATIC_ANTHROPIC_CACHE_TTL = "1h"
_DEFAULT_HISTORY_ANTHROPIC_CACHE_TTL = "5m"
_STATIC_ANTHROPIC_CACHE_TTL_ENV = "ANTHROPIC_CACHE_TTL"
_HISTORY_ANTHROPIC_CACHE_TTL_ENV = "ANTHROPIC_HISTORY_CACHE_TTL"


def _effective_anthropic_cache_ttl(
    default_ttl: str = _DEFAULT_STATIC_ANTHROPIC_CACHE_TTL,
    *,
    env_var: str = _STATIC_ANTHROPIC_CACHE_TTL_ENV,
) -> str:
    """Return the Anthropic prompt-cache TTL AgentFlow will send.

    Defaults to the caller's breakpoint class when unset: 1h for stable
    system/tools prefixes, 5m for sliding history breakpoints. A set-but-
    unrecognized value fails loud rather than silently reverting, so an ops
    typo can't quietly change cache cost — matching the sibling
    ``_prior_turn_cache_min_turns``.
    """
    if default_ttl not in _VALID_ANTHROPIC_CACHE_TTLS:
        raise ValueError(f"default_ttl={default_ttl!r} is not supported (valid: {sorted(_VALID_ANTHROPIC_CACHE_TTLS)})")
    raw = os.environ.get(env_var, "").strip().lower()
    if not raw:
        return default_ttl
    if raw not in _VALID_ANTHROPIC_CACHE_TTLS:
        raise ValueError(f"{env_var}={raw!r} is not supported (valid: {sorted(_VALID_ANTHROPIC_CACHE_TTLS)})")
    return raw


def _cache_control_marker(
    default_ttl: str = _DEFAULT_STATIC_ANTHROPIC_CACHE_TTL,
    *,
    env_var: str = _STATIC_ANTHROPIC_CACHE_TTL_ENV,
) -> dict[str, Any]:
    """Build the Anthropic ``cache_control`` marker, honouring
    ANTHROPIC_CACHE_TTL plus the caller's breakpoint-class default.
    Env is read each call so deployments can rotate without restart and tests
    can monkeypatch; cost is one os.environ.get. A set-but-unrecognized value
    raises ``ValueError`` (see :func:`_effective_anthropic_cache_ttl`).
    """
    if _effective_anthropic_cache_ttl(default_ttl, env_var=env_var) == "5m":
        return {"type": "ephemeral"}
    return {"type": "ephemeral", "ttl": "1h"}


def _cache_write_ttl_for_pricing(model_name: str, cache_write_tokens: int) -> str | None:
    """Return the Anthropic cache-write TTL that affects billing, if any."""
    if cache_write_tokens <= 0:
        return None
    provider = get_model_provider(model_name, default=None)
    if provider in {"anthropic", "bedrock"}:
        return _effective_anthropic_cache_ttl()
    return None


def _prompt_cache_key_part(value: Any, *, fallback: str, max_len: int) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", str(value or fallback).strip().lower()).strip("-_")
    return (cleaned or fallback)[:max_len]


def _openai_prompt_cache_key(
    *,
    model: str,
    tenant_id: str | None,
    agent_name: str | None,
) -> str | None:
    if extract_provider(model) != "openai":
        return None
    tenant_key = hashlib.blake2s(tenant_id.encode("utf-8"), digest_size=5).hexdigest() if tenant_id else "no-tenant"
    model_part = _prompt_cache_key_part(model.rsplit("/", 1)[-1], fallback="model", max_len=18)
    agent_part = _prompt_cache_key_part(agent_name, fallback="agent", max_len=14)
    return f"af:{tenant_key}:{model_part}:{agent_part}"


def _is_message_user_role(msg: dict[str, Any]) -> bool:
    """Return True when an outbound message dict represents a user turn.

    Works for both chat-completions shape (``role`` key present) and
    Responses-API shape (some items have ``type`` instead of ``role`` —
    those are ``function_call`` / ``function_call_output`` helpers and are
    NOT user turns).
    """
    return msg.get("role") is not None and normalize_role(msg["role"]) == "user"


def _is_message_system_role(msg: Mapping[str, Any]) -> bool:
    return msg.get("role") is not None and normalize_role(msg["role"]) in ("system", "developer")


def _validate_anthropic_ordered_system_messages(
    messages: list[dict[str, Any]],
    model_name: str,
) -> None:
    """Reject system blocks that Anthropic's LiteLLM adapter cannot order.

    LiteLLM hoists ``system``/``developer`` messages into the provider system
    prefix. Leading system content remains ordered there; a system block after
    a user turn cannot be represented at its authored position.

    Marked active-turn runtime/steering messages are exempt at *any* position
    after the first user turn, not only trailing ones. They are temporary
    current-turn steering that is deliberately outside the persisted prefix:
    breakpoint placement already skips them and dispatch strips the marker, so
    their authored position carries no ordering contract for the provider
    adapter. They also do not stay trailing — the runtime injects user-role
    continuation messages (parent replies to sub-agents, root-agent artifact
    actions) after them mid-run.

    Message ordering is a property of the provider adapter, not of prompt
    caching, so this is gated on the provider rather than on
    ``_supports_anthropic_prompt_cache`` — a Bedrock Claude model with caching
    disabled still loses the block's position.
    """
    if extract_provider(model_name, default=None) not in _ORDERED_SYSTEM_PREFIX_PROVIDERS:
        return

    first_user_idx = next((index for index, message in enumerate(messages) if _is_message_user_role(message)), None)
    if first_user_idx is None:
        return
    for message in messages[first_user_idx + 1 :]:
        if not _is_message_system_role(message):
            continue
        if message.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True:
            continue
        raise ValueError("Anthropic provider adapter cannot preserve an ordered mid-history system/developer message")


def _is_message_tool_role(msg: dict[str, Any]) -> bool:
    role = msg.get("role")
    if role is not None:
        return normalize_role(role) == "tool"
    return msg.get("type") == "function_call_output"


def _mark_content_parts_for_cache(
    content: Any,
    *,
    default_ttl: str = _DEFAULT_STATIC_ANTHROPIC_CACHE_TTL,
    ttl_env_var: str = _STATIC_ANTHROPIC_CACHE_TTL_ENV,
) -> Any:
    """Return a content value with a ``cache_control`` marker on the last
    text-like part, converting a bare string into a single text part.

    The marker shape is resolved by :func:`_cache_control_marker` so the
    caller doesn't need to think about 5m vs 1h TTL configuration.

    Returns the content unchanged when it is empty/whitespace-only or when no
    text-typed part exists (non-text single parts are left alone — tool output
    or image-only content gains no caching benefit on Anthropic).
    """
    if isinstance(content, str):
        if not content.strip():
            return content
        return [
            {
                "type": "text",
                "text": content,
                "cache_control": _cache_control_marker(default_ttl, env_var=ttl_env_var),
            }
        ]

    if isinstance(content, list):
        new_parts: list[Any] = []
        marked = False
        for part in reversed(content):
            if not marked and isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                new_parts.append({**part, "cache_control": _cache_control_marker(default_ttl, env_var=ttl_env_var)})
                marked = True
                continue
            new_parts.append(part)
        new_parts.reverse()
        return new_parts if marked else content

    return content


def _content_already_cache_marked(content: Any) -> bool:
    """Return True when *content* already carries a ``cache_control`` marker
    on any text-like part.

    Used by ``_apply_anthropic_history_cache`` to detect messages that
    ``_apply_anthropic_prompt_cache`` (or a previous pass) has already
    tagged, so the history walk doesn't redundantly re-mark the same
    position and waste the breakpoint budget.

    A bare string is never "already marked" — only list-shaped content
    carries cache_control markers.
    """
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") in ("text", "input_text") and "cache_control" in part:
            return True
    return False


def _count_cache_control_markers(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(
        1
        for part in content
        if isinstance(part, dict) and part.get("type") in ("text", "input_text") and "cache_control" in part
    )


def _valid_system_cache_offsets(raw_offsets: Any, content: Any) -> list[int]:
    if isinstance(raw_offsets, int):
        offsets = [raw_offsets]
    elif isinstance(raw_offsets, (list, tuple)):
        offsets = list(raw_offsets)
    else:
        return []
    if not isinstance(content, str):
        return []

    # Offsets are exact character split points. Sorting makes the split order
    # strictly increasing, and exact duplicates are the only duplicate form:
    # "near duplicates" are distinct prefixes and must remain distinct.
    valid_offsets = sorted(offset for offset in offsets if isinstance(offset, int) and 0 < offset < len(content))
    deduped_offsets: list[int] = []
    for offset in valid_offsets:
        if not deduped_offsets or deduped_offsets[-1] != offset:
            deduped_offsets.append(offset)
    return deduped_offsets


def _first_system_developer_breakpoint_count(messages: Sequence[Mapping[str, Any]]) -> int:
    """Return breakpoint count for the single front system/developer prompt.

    ``_apply_anthropic_prompt_cache`` only marks the first system/developer
    message. Later system/developer-shaped internal messages are not part of
    the provider front prompt budget here.
    """
    for msg in messages:
        role = msg.get("role")
        if role is None or normalize_role(role) not in ("system", "developer"):
            continue

        marker_count = _count_cache_control_markers(msg.get("content"))
        if marker_count:
            return marker_count
        return len(_valid_system_cache_offsets(msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY), msg.get("content")))
    return 0


def _count_message_content_blocks(msg: dict[str, Any]) -> int:
    """Count the Anthropic content blocks a single outbound message contributes.

    Anthropic's prompt-cache lookback window is measured in **content
    blocks**, not messages: each text / image / tool_use / tool_result part
    is one block. This mirrors how AgentFlow's outbound message shapes expand
    into Anthropic Messages-API content blocks:

    - an assistant ``tool_calls`` list → one ``tool_use`` block per call,
      plus a text block when the message also carries non-empty text content;
    - an assistant ``thinking_blocks`` list → one thinking block per entry;
    - a ``tool`` role message (chat shape) or ``function_call_output`` item
      (Responses shape) → one ``tool_result`` block;
    - a ``function_call`` item (Responses shape) → one ``tool_use`` block;
    - string ``content`` → one text block (empty/whitespace-only → zero);
    - list ``content`` → one block per part.

    Used by ``_apply_anthropic_history_cache`` to position the intermediate
    breakpoint the same way Anthropic walks the lookback window.
    """
    item_type = msg.get("type")
    if item_type == "function_call":
        return 1
    if _is_message_tool_role(msg):  # role == tool OR type == function_call_output
        return 1

    count = 0
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        count += len(tool_calls)

    thinking_blocks = msg.get("thinking_blocks")
    if isinstance(thinking_blocks, list):
        count += len(thinking_blocks)

    content = msg.get("content")
    if isinstance(content, str):
        if content.strip():
            count += 1
    elif isinstance(content, list):
        count += len(content)
    return count


def _count_user_turns(messages: list[dict[str, Any]]) -> int:
    """Count user-role messages — one per completed user turn.

    The trailing user message(s) are the active turn; every earlier user
    message represents a prior round-trip whose response is now stable
    history eligible for the prior-turn breakpoint.
    """
    return sum(1 for msg in messages if _is_message_user_role(msg))


def _is_active_turn_runtime_context_message(msg: dict[str, Any]) -> bool:
    return msg.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True


def _tool_request_ids(msg: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tool_call in tool_calls:
            if isinstance(tool_call, dict) and isinstance(tool_call.get("id"), str):
                ids.add(tool_call["id"])
    if msg.get("type") == "function_call":
        call_id = msg.get("call_id")
        if isinstance(call_id, str):
            ids.add(call_id)

    content = msg.get("content")
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in {"tool_use", "function_call"}:
                continue
            part_id = part.get("id") or part.get("call_id")
            if isinstance(part_id, str):
                ids.add(part_id)
    return ids


def _tool_result_id(msg: dict[str, Any]) -> str | None:
    if not _is_message_tool_role(msg):
        return None
    for key in ("tool_call_id", "call_id"):
        value = msg.get(key)
        if isinstance(value, str):
            return value
    return None


def _latest_completed_tool_result_index_after_latest_user(messages: list[dict[str, Any]]) -> int | None:
    """Return the latest tool result that matches a request in the active turn.

    The prior-turn min-turn gate protects short chats from speculative
    cross-turn cache writes. A tool loop is different: the next Anthropic
    request reuses the same prefix seconds later inside the same user turn,
    so the history breakpoint pays back immediately even on the first turn. We
    match tool result ids to earlier tool request ids so an incomplete trailing
    request cannot make an unrelated earlier result look like the latest stable
    prefix.
    """
    latest_user_idx: int | None = None
    for message_idx in reversed(range(len(messages))):
        if _is_message_user_role(messages[message_idx]):
            latest_user_idx = message_idx
            break
    if latest_user_idx is None or latest_user_idx == len(messages) - 1:
        return None

    last_stable_idx = len(messages) - 1
    while last_stable_idx > latest_user_idx and _is_active_turn_runtime_context_message(messages[last_stable_idx]):
        last_stable_idx -= 1
    if last_stable_idx == latest_user_idx:
        return None

    pending_tool_request_ids: set[str] = set()
    latest_completed_idx: int | None = None
    for tool_idx, msg in enumerate(messages[latest_user_idx + 1 : last_stable_idx + 1], start=latest_user_idx + 1):
        pending_tool_request_ids.update(_tool_request_ids(msg))
        result_id = _tool_result_id(msg)
        if result_id is None:
            continue
        if result_id in pending_tool_request_ids:
            pending_tool_request_ids.remove(result_id)
            latest_completed_idx = tool_idx

    if pending_tool_request_ids:
        return None
    if latest_completed_idx != last_stable_idx:
        return None
    return latest_completed_idx


_PRIOR_TURN_CACHE_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_PRIOR_TURN_CACHE_FALSY: frozenset[str] = frozenset({"0", "false", "no", "off"})


def _prior_turn_cache_enabled() -> bool:
    """Return True when the prior-turn cache breakpoint is turned on.

    Defaults to **on** because multi-turn chat is the dominant workload and
    each additional turn re-sends the entire conversation history; without
    this breakpoint the prior turns pay full input cost every time past
    the tools/system prefix. Set ``ANTHROPIC_PRIOR_TURN_CACHE=0`` (or
    ``false``/``no``/``off``) to disable for workloads where single-turn
    requests dominate and the per-turn write cost outweighs cache hits.

    A set-but-unrecognized value fails loud (``ValueError``) rather than
    silently staying enabled, so an ops typo (``ture``) can't quietly leave
    caching on — matching the sibling ``_effective_anthropic_cache_ttl`` and
    ``_prior_turn_cache_min_turns``.
    """
    raw = os.environ.get("ANTHROPIC_PRIOR_TURN_CACHE", "").strip().lower()
    if not raw:
        return True
    if raw in _PRIOR_TURN_CACHE_TRUTHY:
        return True
    if raw in _PRIOR_TURN_CACHE_FALSY:
        return False
    raise ValueError(
        f"ANTHROPIC_PRIOR_TURN_CACHE={raw!r} is not supported "
        f"(valid: {sorted(_PRIOR_TURN_CACHE_TRUTHY | _PRIOR_TURN_CACHE_FALSY)})"
    )


_DEFAULT_PRIOR_TURN_CACHE_MIN_TURNS = 4


def _prior_turn_cache_min_turns() -> int:
    """Minimum number of completed user turns before the sliding prior-turn
    cache breakpoint is placed.

    The prior-turn breakpoint marks the last non-user message before the
    active turn, so its position slides forward by one turn on every
    request. Each new position is a cache *write* (Anthropic bills cache
    writes at the 1.25x premium), and that write only pays back if a
    *later* turn reuses the prefix. For short chats that stop after one or
    two exchanges the write is never reused, so the breakpoint is pure
    loss on top of the already-cached system/tools prefix.

    Gating on a minimum prior-turn count defers the first sliding write
    until the session is long enough that continued reuse is statistically
    likely. The system-prompt and tool-definition breakpoints are
    unaffected — they cover the large stable prefix on turn 2+ regardless.

    Tunable via ``ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS`` (default 4). A
    malformed value fails loud rather than silently reverting so an ops
    typo can't quietly disable the gate.
    """
    raw = os.environ.get("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", "").strip()
    if not raw:
        return _DEFAULT_PRIOR_TURN_CACHE_MIN_TURNS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS must be an integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS must be >= 1, got {value}")
    return value


def _without_cache_breakpoint_offset(msg: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``msg`` with the cache-breakpoint sidecar key
    removed, or the input unchanged when the key is absent."""
    if SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY not in msg:
        return msg
    stripped = dict(msg)
    stripped.pop(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, None)
    return stripped


def _strip_system_cache_breakpoint_offset(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove the ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar from every
    system/developer message before dispatch.

    Only ``_apply_anthropic_prompt_cache`` reads the sidecar (and it already
    drops the key when it splits). This unconditional pass covers the
    non-Anthropic path, where the cache helper is a no-op, so no provider ever
    receives the internal key. Returns the input unchanged when no message
    carries it.
    """
    stripped: list[dict[str, Any]] = []
    changed = False
    for msg in messages:
        role = msg.get("role")
        if (
            role is not None
            and normalize_role(role) in ("system", "developer")
            and SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY in msg
        ):
            stripped.append(_without_cache_breakpoint_offset(msg))
            changed = True
            continue
        stripped.append(msg)
    return stripped if changed else messages


def _apply_anthropic_prompt_cache(messages: list[dict[str, Any]], model_name: str) -> list[dict[str, Any]]:
    """Return a message list with Anthropic ``cache_control`` markers on the
    longest stable prefix, or the input unchanged when the model is not
    Anthropic.

    Strategy (first cache breakpoint):

    - When the first system/developer message carries a
      ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar, split its string content
      at that character offset, or tuple of offsets, and place ``cache_control``
      on each stable prefix part. The prompt mixin sets offsets at the end of
      the agent-static prefix and, when present, the tenant-static catalog
      prefix, so those cached prefixes are shareable while per-user
      identity/preferences/memory stay outside them.
    - Without the sidecar (single-segment system prompt), the whole content is
      wrapped in one text part and marked.

    The sidecar key is stripped from the returned system/developer message on
    every branch; callers also run an unconditional strip pass so non-Anthropic
    dispatch (where this helper is a no-op) never forwards it to a provider.

    Anthropic supports up to 4 breakpoints total. Other breakpoints layer in via
    dedicated helpers: tool definitions via ``_apply_anthropic_tool_cache`` and
    prior conversation turns via ``_apply_anthropic_history_cache``. When the
    system prompt uses two markers, history keeps the prior-turn marker and
    trades away the intermediate lookback anchor.

    The returned list is a shallow copy with the system/developer entry
    replaced if caching applied; other entries keep their original dict
    reference (callers must not mutate them in place).
    """
    if not _supports_anthropic_prompt_cache(model_name) or not messages:
        return messages

    updated: list[dict[str, Any]] = []
    applied = False
    for msg in messages:
        if applied:
            updated.append(msg)
            continue
        role = msg.get("role")
        if role is None or normalize_role(role) not in ("system", "developer"):
            updated.append(msg)
            continue
        content = msg.get("content")
        # Split points must be applied in ascending byte order; duplicates are
        # dropped because they would create empty marked text parts without
        # adding cache coverage.
        offsets = _valid_system_cache_offsets(msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY), content)
        if offsets and isinstance(content, str):
            marked_content: Any = []
            start = 0
            for offset in offsets:
                marked_content.append(
                    {"type": "text", "text": content[start:offset], "cache_control": _cache_control_marker()}
                )
                start = offset
            marked_content.append({"type": "text", "text": content[start:]})
        else:
            marked_content = _mark_content_parts_for_cache(content)
            if marked_content is content:
                updated.append(_without_cache_breakpoint_offset(msg))
                continue
        # Always a fresh copy: never mutate the caller's message in place.
        new_msg = dict(msg)
        new_msg.pop(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, None)
        new_msg["content"] = marked_content
        updated.append(new_msg)
        applied = True
    return updated


# Identity-keyed cache for ``_apply_anthropic_tool_cache``. Same shape as
# ``_TOOLS_TO_RESPONSES_CACHE`` — strong ``tools_ref`` in the value keeps
# the key alive, ``is tools`` check on hit guards against id recycling.
# The cache_control marker (5m vs 1h ephemeral) is folded into the key as
# a tuple so a mid-process TTL rotation (``ANTHROPIC_CACHE_TTL`` env flip)
# misses this cache and rebuilds — the whole point of making
# ``_cache_control_marker`` read env every call. Model name is NOT in the
# key because the output is byte-identical across Anthropic models.
_ANTHROPIC_TOOL_CACHE_OUTPUTS: dict[
    tuple[int, tuple[tuple[str, Any], ...]],
    tuple[list[dict[str, Any]], list[dict[str, Any]]],
] = {}
_ANTHROPIC_TOOL_CACHE_OUTPUTS_MAX = 32


def _apply_anthropic_tool_cache(
    tools: list[dict[str, Any]] | None,
    model_name: str,
) -> list[dict[str, Any]] | None:
    """Mark the last tool definition with ``cache_control: ephemeral`` for
    Anthropic, caching the entire tools array as one stable prefix.

    Anthropic honours a single cache breakpoint set on the last tool in the
    array: cache_control placed there covers tools[0] through tools[-1] as
    one content-hash-keyed block. LiteLLM preserves the ``cache_control``
    field when translating through the ``anthropic/*`` bridge in both the
    chat-completions and Responses-API code paths.

    The input list is shape-agnostic (OpenAI chat-completions
    ``{"type": "function", "function": {...}}`` and Responses-API
    ``{"type": "function", "name": ..., ...}`` both work): we add
    ``cache_control`` to the top-level tool dict without touching the
    nested ``function`` sub-dict, which matches LiteLLM's expected
    location.

    Tool-definition caching is especially valuable because the tool block
    is typically the *largest* stable segment of the request (often
    10-25k tokens for a full agent) — the biggest win after caching the
    system prompt in ``_apply_anthropic_prompt_cache``.

    Output is memoized by (id(tools), marker) — see
    ``_ANTHROPIC_TOOL_CACHE_OUTPUTS``. Never mutates the input list or
    shared ``Tool._tool_definition`` references.
    """
    if not tools or not _supports_anthropic_prompt_cache(model_name):
        return tools

    marker = _cache_control_marker()
    cache = _ANTHROPIC_TOOL_CACHE_OUTPUTS
    # dict isn't hashable; freeze it as sorted tuple items for the key.
    key = (id(tools), tuple(sorted(marker.items())))
    cached = cache.get(key)
    if cached is not None and cached[0] is tools:
        return cached[1]

    updated = list(tools)
    last = updated[-1]
    if not isinstance(last, dict):
        return tools
    updated[-1] = {**last, "cache_control": marker}

    if len(cache) >= _ANTHROPIC_TOOL_CACHE_OUTPUTS_MAX and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = (tools, updated)
    return updated


_HISTORY_INTERMEDIATE_BACK_BLOCKS = 18
_HISTORY_LOOKBACK_BLOCKS = 20


def _apply_anthropic_history_cache(
    messages: list[dict[str, Any]],
    model_name: str,
) -> list[dict[str, Any]]:
    """Place up to two sliding ``cache_control`` breakpoints over the
    conversation history in a single backward pass: a *prior-turn* breakpoint
    that caches the whole history up to turn N-1, and an *intermediate*
    breakpoint that keeps the prior-turn breakpoint inside Anthropic's
    20-content-block cache lookback window on tool-heavy turns.

    Two-breakpoint strategy
    -----------------------
    Anthropic resolves a cache *read* by walking back at most **20 content
    blocks** from each ``cache_control`` breakpoint to find a prior cache
    write. Multi-turn chat re-sends the entire history every request, so a
    breakpoint on the last stable (non-active) message lets turn N+1 pay the
    ~0.1x cached-token rate on everything up to turn N-1 instead of full input
    price. That is the **prior-turn** breakpoint; it slides forward one turn
    per request.

    In an agentic loop a single round-trip can append ~20 blocks at once (e.g.
    10 parallel ``tool_use`` + 10 ``tool_result``). That slides the prior-turn
    breakpoint 20+ blocks past its previous write, the lookback misses, and the
    ENTIRE history silently re-writes (1.25x) instead of reading (0.1x). The
    **intermediate** breakpoint, anchored ``_HISTORY_INTERMEDIATE_BACK_BLOCKS``
    (18) blocks back from the prior-turn one, adds a second anchor with its own
    20-block lookback.

    Covered range and the dead-band residual
    -----------------------------------------
    Two anchors ~18 blocks apart, each carrying a 20-block lookback, tolerate a
    per-turn growth of up to ~36 content blocks before both reads miss —
    roughly double the ~20 the prior-turn breakpoint provides alone. The
    intermediate is placed only when a markable anchor lands in the window
    ``[_HISTORY_INTERMEDIATE_BACK_BLOCKS, _HISTORY_LOOKBACK_BLOCKS]`` (18-20
    blocks back): closer than 18 wastes the slot (the prior-turn lookback
    already covers it), and an anchor more than 20 blocks back would sit
    outside the prior-turn breakpoint's lookback, leaving an irreducible
    dead-band of turn sizes that *neither* breakpoint can read. When the only
    markable candidate falls in that dead-band, the intermediate is not placed
    — an accepted, documented partial miss, not full coverage.

    Breakpoint budget
    -----------------
    Anthropic allows at most **4** ``cache_control`` breakpoints per request.
    This pass places at most two (prior-turn + intermediate). When the system
    prompt already carries both agent-static and tenant-static breakpoints, this
    pass spends only the prior-turn breakpoint so the tool-definition breakpoint
    (``_apply_anthropic_tool_cache``) still fits inside the budget. The
    intermediate walk stops at the front (already-marked system) breakpoint and
    at message index 0, so it can never cross the system breakpoint or mark the
    same message twice.

    Gating and no-ops
    -----------------
    Returns the input unchanged for non-Anthropic models, conversations shorter
    than 3 messages, when ``_prior_turn_cache_enabled`` is off, when the
    conversation has fewer than ``_prior_turn_cache_min_turns`` completed user
    turns and is not inside an active tool loop, and when no markable non-user
    content distinct from the system breakpoint exists. The "only place the
    intermediate when stable history exceeds 20 blocks" rule falls out of the
    single walk: if the front breakpoint (or index 0) is reached before 18
    blocks accumulate, the front's own 20-block lookback already reaches the
    prior-turn breakpoint and no intermediate is placed.

    Precondition
    ------------
    ``_validate_anthropic_ordered_system_messages`` has already run on this
    list, so the only system/developer message after the first user turn is the
    marked request-scoped runtime context. The backward walks therefore need no
    system-role tests of their own: the leading system message is either already
    carrying the front breakpoint (and skipped as already-marked) or has no
    markable text at all.

    The returned list is a shallow copy with only the marked messages replaced
    by new dicts; the caller's list and message dicts are never mutated.
    """
    if not _supports_anthropic_prompt_cache(model_name) or len(messages) < 3:
        return messages
    if not _prior_turn_cache_enabled():
        return messages
    latest_tool_result_idx = _latest_completed_tool_result_index_after_latest_user(messages)
    if _count_user_turns(messages) < _prior_turn_cache_min_turns() and latest_tool_result_idx is None:
        return messages
    system_breakpoints = _first_system_developer_breakpoint_count(messages)
    # Tool caching currently spends exactly one Anthropic breakpoint. If
    # _apply_anthropic_tool_cache ever marks multiple tool entries, revisit
    # this budget before allowing two system plus one history breakpoint.
    max_history_breakpoints = 1 if system_breakpoints >= 2 else 2

    # Prior-turn breakpoint. In an active tool loop, place it directly on the
    # latest matched tool result so the next iteration reads everything through
    # that result from cache. For ordinary multi-turn chat, skip the trailing
    # active user/tool tail, then walk backward to the last stable non-user
    # message before the active turn. Skipping already-marked content avoids
    # re-placing on the slot ``_apply_anthropic_prompt_cache`` owns (Anthropic
    # treats a second mark at the same position as one breakpoint — a wasted
    # slot).
    prior_turn_idx: int | None = None
    prior_turn_content: Any = None
    intermediate_walk_start_idx: int | None = None
    if latest_tool_result_idx is not None:
        content = messages[latest_tool_result_idx].get("content")
        intermediate_walk_start_idx = latest_tool_result_idx
        if not _content_already_cache_marked(content):
            marked = _mark_content_parts_for_cache(
                content,
                default_ttl=_DEFAULT_HISTORY_ANTHROPIC_CACHE_TTL,
                ttl_env_var=_HISTORY_ANTHROPIC_CACHE_TTL_ENV,
            )
            if marked is not content:
                prior_turn_idx = latest_tool_result_idx
                prior_turn_content = marked
    else:
        idx = len(messages) - 1
        while idx >= 0 and (
            _is_message_user_role(messages[idx])
            or _is_message_tool_role(messages[idx])
            or _is_active_turn_runtime_context_message(messages[idx])
        ):
            idx -= 1

        while idx >= 0:
            target = messages[idx]
            if _is_message_user_role(target):
                idx -= 1
                continue
            content = target.get("content")
            if _content_already_cache_marked(content):
                idx -= 1
                continue
            marked = _mark_content_parts_for_cache(
                content,
                default_ttl=_DEFAULT_HISTORY_ANTHROPIC_CACHE_TTL,
                ttl_env_var=_HISTORY_ANTHROPIC_CACHE_TTL_ENV,
            )
            if marked is not content:
                prior_turn_idx = idx
                prior_turn_content = marked
                intermediate_walk_start_idx = idx
                break
            idx -= 1

    if intermediate_walk_start_idx is None:
        # No markable non-user content distinct from the system breakpoint.
        return messages
    if max_history_breakpoints <= 1:
        if prior_turn_idx is None:
            return messages
        updated = list(messages)
        updated[prior_turn_idx] = {**messages[prior_turn_idx], "content": prior_turn_content}
        return updated

    # Intermediate breakpoint: keep stepping back from the prior-turn position,
    # accumulating the content-block distance of each message stepped over.
    # Place the first markable, non-user, not-already-marked message whose
    # distance lands in [BACK_BLOCKS, LOOKBACK_BLOCKS] (18-20). Stop at the
    # front breakpoint (already-marked system) or index 0, and stop if the
    # distance overshoots LOOKBACK_BLOCKS before a candidate is found (the
    # dead-band: a marker past 20 blocks is unreadable by the prior-turn
    # breakpoint).
    intermediate_idx: int | None = None
    intermediate_content: Any = None
    distance = 0
    m = intermediate_walk_start_idx - 1
    while m >= 0:
        candidate = messages[m]
        candidate_content = candidate.get("content")
        if _content_already_cache_marked(candidate_content):
            # Reached the front (system) breakpoint — never cross it.
            break
        distance += _count_message_content_blocks(messages[m + 1])
        if distance > _HISTORY_LOOKBACK_BLOCKS:
            break
        if distance >= _HISTORY_INTERMEDIATE_BACK_BLOCKS and not _is_message_user_role(candidate):
            marked = _mark_content_parts_for_cache(
                candidate_content,
                default_ttl=_DEFAULT_HISTORY_ANTHROPIC_CACHE_TTL,
                ttl_env_var=_HISTORY_ANTHROPIC_CACHE_TTL_ENV,
            )
            if marked is not candidate_content:
                intermediate_idx = m
                intermediate_content = marked
                break
        m -= 1

    if prior_turn_idx is None and intermediate_idx is None:
        return messages

    updated = list(messages)
    if prior_turn_idx is not None:
        updated[prior_turn_idx] = {**messages[prior_turn_idx], "content": prior_turn_content}
    if intermediate_idx is not None:
        updated[intermediate_idx] = {**messages[intermediate_idx], "content": intermediate_content}
    return updated
