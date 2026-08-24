#!/usr/bin/env python
"""End-to-end live prompt-cache soak through the real AgentFlow runtime.

Question
--------
The A1 experiment (``scripts/experiments/a1_history_cache_attribution.py``,
recorded in ``docs/context-ledger-decisions.md``, row A1) proved
the ``<sent_at/>`` stamping fix at the *dispatch* layer, driving
``LiteLLMService.create_chat_completion`` directly with a synthetic in-memory
history. That leaves the load-bearing production question open: does the byte
stability survive the *real* pipeline, where every turn's history is thrown away
and rebuilt from ``conversation_parts`` rows?

This soak answers it. Nothing about the history is carried in memory between
turns. Every turn:

1. rebuilds the LLM history from the database through the real
   ``Agent._rebuild_llm_history_from_parts`` (snapshot cache + delta/full
   cursors + ``stamp_user_message`` rendering from each part's immutable
   ``started_at``),
2. persists the new user message as a real ``conversation_parts`` row through
   the real ``ConversationService.add_user_message_part``,
3. runs a real ``MainAgent`` built by ``AgentFactory.create_from_db`` against a
   real tenant database, with the real tool loop, real prompt assembly, real
   hydration eviction and real compaction.

That is the same call sequence ``app/endpoints/chat_preparation.py`` performs
for a chat turn; only the HTTP/auth layer above it is skipped.

Forced boundaries
-----------------
The point of the soak is the boundaries that could break byte stability in the
real system but cannot exist in a synthetic harness:

* **Cold rebuild** -- ``invalidate_history_caches`` is called before the rebuild
  on the configured turns, simulating a worker restart. The snapshot cache is
  emptied and the history is rebuilt from raw parts. If the rebuild is truly
  byte-identical the provider's cache reads must not reset.
* **Hydration eviction** -- a registered evictable tool emits a payload past
  ``EVICTION_SIZE_THRESHOLD``; three user turns later ``evict_stale_tool_results``
  rewrites it to a stub. That is a real, expected mid-history edit, and the soak
  records the divergence it causes rather than pretending it does not happen.
* **Compaction** -- optionally, the memory manager's compaction threshold is
  lowered for a final segment so the summarizer runs and the summary boundary's
  divergence is recorded.

Measured per provider request: ``input_tokens``, ``cache_read_input_tokens``,
``cache_creation_input_tokens``, the realized hit rate, TTFT split into the
in-process pre-dispatch cost and the provider's own latency, and the ordered
post-transform Anthropic body digests (teed from ``AnthropicConfig.transform_request``,
reusing the A1 helpers) so every cache miss can be attributed to a block.

Usage
-----
    export $(grep -E '^ANTHROPIC_API_KEY=' .env)
    uv run python scripts/experiments/e2e_cache_soak.py

The script provisions its own scratch tenant database, runs, writes
``docs/evidence/e2e-cache-soak-<UTC date>.json``, and drops the database. It
refuses to run against the ``syncly`` tenant. Only digests, token counts and
timings are recorded -- never prompt content.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The A1 digest helpers are imported lazily, inside the functions that use
# them: importing that module pulls in ``config.settings``, which snapshots
# DATABASE_URL / REDIS_URL from the environment at import time. The scratch
# tenant's environment is not known until argv is parsed, so no framework
# module may be imported at module scope.

MODEL = "anthropic/claude-haiku-4-5-20251001"
PROVIDER_MODEL = "claude-haiku-4-5-20251001"
TEMPERATURE = 0.0
MAX_TOKENS = 320
DEFAULT_TURNS = 16
MAIN_AGENT_NAME = "MainAgent"
FORBIDDEN_TENANTS = frozenset({"syncly"})
TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]{2,48}$")

# Registry rates for the model under test (USD per token). Asserted against
# litellm's registry at run time so a registry drift cannot silently rewrite the
# cost comparison.
RATE_INPUT = 1e-06
RATE_OUTPUT = 5e-06
RATE_CACHE_READ = 1e-07
RATE_CACHE_WRITE_5M = 1.25e-06


# --------------------------------------------------------------------------
# Scratch evictable tool
# --------------------------------------------------------------------------
# Registered the ordinary way, through the real @tool decorator, so the real
# registry reports it evictable and the real hydration sweep can stub it. Its
# payload is deterministic and comfortably past EVICTION_SIZE_THRESHOLD (5,000
# chars), which is what makes the eviction boundary fire on a known turn.

_LEDGER_ROWS = 120


def build_ledger_payload(depot: str) -> str:
    """Deterministic >5,000-char ledger dump for a depot code."""
    rows = [
        {
            "row": index,
            "depot": depot,
            "lane": f"LN-{index % 17}",
            "pallets": 100 + (index * 7) % 400,
            "variance": round(((index * 37) % 1000) / 1000, 3),
            "status": ("in_transit", "delivered", "held", "exception")[index % 4],
        }
        for index in range(_LEDGER_ROWS)
    ]
    return json.dumps({"depot": depot, "rows": rows}, sort_keys=True)


def register_scratch_tool() -> None:
    """Register the soak's evictable tool through the real decorator."""
    from framework.decorators import tool

    @tool(
        name="soak_ledger_dump",
        label="Soak Ledger Dump",
        description=(
            "Dump the full synthetic freight ledger for a depot. Returns a large "
            "deterministic JSON payload. Call this when the user asks to dump or "
            "audit a depot's ledger."
        ),
        tags=["soak", "ledger"],
        group="Soak",
        icon="table",
        evictable=True,
    )
    async def soak_ledger_dump(depot: str) -> str:
        """Dump the synthetic ledger for a depot.

        Args:
            depot: Depot code, e.g. DP-3.
        """
        return build_ledger_payload(depot)


# --------------------------------------------------------------------------
# Conversation script
# --------------------------------------------------------------------------
# Every turn names its tool explicitly so the tool loop fires deterministically
# at temperature 0, giving two provider requests per turn (the tool call, then
# the answer after the result). Ledger turns are placed so the eviction sweep
# has three clean user turns to age a payload across.

_CALC_TURNS: list[tuple[str, str]] = [
    ("17 * 23", "Use the calculator tool to compute 17 * 23, then state the result."),
    ("81 / 3", "Use the calculator tool to compute 81 / 3, then state the result."),
    ("144 sqrt", "Use the calculator tool to take the square root of 144, then state the result."),
    ("2 ^ 10", "Use the calculator tool to compute 2 ^ 10, then state the result."),
    ("905 - 388", "Use the calculator tool to compute 905 - 388, then state the result."),
    ("47 * 61", "Use the calculator tool to compute 47 * 61, then state the result."),
    ("1024 / 16", "Use the calculator tool to compute 1024 / 16, then state the result."),
    ("529 sqrt", "Use the calculator tool to take the square root of 529, then state the result."),
    ("3 ^ 7", "Use the calculator tool to compute 3 ^ 7, then state the result."),
    ("7777 - 1234", "Use the calculator tool to compute 7777 - 1234, then state the result."),
    ("96 * 45", "Use the calculator tool to compute 96 * 45, then state the result."),
    ("841 sqrt", "Use the calculator tool to take the square root of 841, then state the result."),
]

_LEDGER_DEPOTS = ["DP-3", "DP-1", "DP-7", "DP-9"]


def build_turn_script(turns: int) -> list[tuple[str, str]]:
    """Build ``turns`` (label, user_text) pairs, interleaving ledger dumps.

    Ledger turns land every fourth turn so each dump has exactly the three
    following user turns the hydration sweep needs before it stubs the payload.
    """
    script: list[tuple[str, str]] = []
    calc_index = 0
    ledger_index = 0
    for turn in range(1, turns + 1):
        if turn % 4 == 3:
            depot = _LEDGER_DEPOTS[ledger_index % len(_LEDGER_DEPOTS)]
            ledger_index += 1
            script.append(
                (
                    f"ledger {depot}",
                    f"Use the soak_ledger_dump tool to dump the ledger for depot {depot}, "
                    "then tell me only how many rows it returned.",
                )
            )
        else:
            label, text = _CALC_TURNS[calc_index % len(_CALC_TURNS)]
            calc_index += 1
            script.append((label, text))
    return script


# --------------------------------------------------------------------------
# Instrumentation
# --------------------------------------------------------------------------


@dataclass
class PendingRequest:
    """The in-flight provider request being timed and digested."""

    t_enter: float
    model: str | None
    execution_role: str | None
    t_dispatch: float | None = None
    t_first_content: float | None = None
    body: dict[str, Any] | None = None
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class RequestRecord:
    """One completed provider request, fully attributed."""

    turn: int
    request_index: int
    leg: int
    execution_role: str | None
    usage: dict[str, Any]
    block_digests: list[dict[str, Any]]
    normalized_digests: list[dict[str, Any]]
    cache_control: list[dict[str, Any]]
    block_count: int
    ttft_ms: float | None
    pre_dispatch_ms: float | None
    provider_ttft_ms: float | None
    history_message_count: int | None = None
    boundary: str | None = None


class Tap:
    """Collects every Anthropic request the runtime makes, in order."""

    def __init__(self) -> None:
        self.pending: PendingRequest | None = None
        self.completed: list[PendingRequest] = []
        self.installed = False

    def install(self) -> None:
        if self.installed:
            return
        self.installed = True

        import litellm
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        from framework.llm.litellm_service import LiteLLMService

        tap = self

        original_create = LiteLLMService.create_chat_completion

        async def tapped_create(self_service: Any, *args: Any, **kwargs: Any) -> Any:
            """Start the clock where the agent hands the request to the LLM
            service -- before the pre-dispatch context guard re-tokenizes."""
            tap.pending = PendingRequest(
                t_enter=time.perf_counter(),
                model=kwargs.get("model"),
                execution_role=kwargs.get("execution_role"),
            )
            try:
                return await original_create(self_service, *args, **kwargs)
            finally:
                if tap.pending is not None:
                    tap.completed.append(tap.pending)
                    tap.pending = None

        LiteLLMService.create_chat_completion = tapped_create  # type: ignore[method-assign]

        original_transform = AnthropicConfig.transform_request

        def tapped_transform(self_config: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            body = original_transform(self_config, *args, **kwargs)
            if tap.pending is not None:
                tap.pending.body = body
            return body

        AnthropicConfig.transform_request = tapped_transform  # type: ignore[method-assign]

        original_acompletion = litellm.acompletion

        async def tapped_acompletion(*args: Any, **kwargs: Any) -> Any:
            pending = tap.pending
            if pending is not None:
                pending.t_dispatch = time.perf_counter()
            result = await original_acompletion(*args, **kwargs)
            if pending is None or not hasattr(result, "__aiter__"):
                if pending is not None:
                    tap._absorb_usage(pending, getattr(result, "usage", None))
                return result
            return tap._wrap_stream(result, pending)

        litellm.acompletion = tapped_acompletion  # type: ignore[assignment]

    def _wrap_stream(self, stream: Any, pending: PendingRequest) -> Any:
        """Wrap a streaming response to time first content and absorb usage."""
        tap = self

        async def generator() -> Any:
            async for chunk in stream:
                if pending.t_first_content is None and _chunk_has_content(chunk):
                    pending.t_first_content = time.perf_counter()
                tap._absorb_usage(pending, getattr(chunk, "usage", None))
                yield chunk

        return generator()

    @staticmethod
    def _absorb_usage(pending: PendingRequest, usage: Any) -> None:
        """Record provider usage counters, keeping the richest report seen.

        Streamed usage arrives split across chunks (``message_start`` carries the
        cache counters, the terminal chunk the output count), so fields are
        merged rather than replaced.
        """
        if usage is None:
            return
        for key in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            value = getattr(usage, key, None)
            if value is None and isinstance(usage, dict):
                value = usage.get(key)
            if value is None:
                details = getattr(usage, "prompt_tokens_details", None)
                if details is not None:
                    value = getattr(details, key.replace("cache_read_input_tokens", "cached_tokens"), None)
            if value is not None and (key not in pending.usage or (value or 0) > (pending.usage.get(key) or 0)):
                pending.usage[key] = int(value)


def _chunk_has_content(chunk: Any) -> bool:
    """Whether a streamed chunk carries the first real content or tool call."""
    choices = getattr(chunk, "choices", None) or []
    for choice in choices:
        delta = getattr(choice, "delta", None)
        if delta is None:
            continue
        if getattr(delta, "content", None):
            return True
        if getattr(delta, "tool_calls", None):
            return True
    return False


TAP = Tap()


# --------------------------------------------------------------------------
# Derived metrics
# --------------------------------------------------------------------------


def uncached_input(usage: dict[str, Any]) -> int:
    """Input tokens the provider billed at full rate this request.

    Anthropic reports ``input_tokens`` exclusive of both cache counters, so the
    uncached portion is that value plus whatever was written to cache this
    request (a write is billed as fresh input at the write multiplier).
    """
    return int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)


def hit_rate(usage: dict[str, Any]) -> float:
    """Realized cache hit rate: reads over reads plus uncached input."""
    reads = int(usage.get("cache_read_input_tokens") or 0)
    total = reads + uncached_input(usage)
    return (reads / total) if total else 0.0


def request_cost(usage: dict[str, Any]) -> float:
    """Actual USD for one request at registry rates."""
    return (
        int(usage.get("input_tokens") or 0) * RATE_INPUT
        + int(usage.get("cache_creation_input_tokens") or 0) * RATE_CACHE_WRITE_5M
        + int(usage.get("cache_read_input_tokens") or 0) * RATE_CACHE_READ
        + int(usage.get("output_tokens") or 0) * RATE_OUTPUT
    )


def prefix_cost(usage: dict[str, Any], static_prefix_tokens: int) -> float:
    """USD the same request would have cost in the pre-fix world.

    The pre-fix measurement (A1, production arm) is unambiguous: the volatile
    trailing ``system[]`` block invalidated every message-level cached prefix, so
    reads were pinned flat at the static tools+system prefix while the cached
    region beyond it had to be re-written at the 1.25x rate on every request.

    Only the *cached region* is re-priced. Tokens the provider billed as plain
    uncached input are billed identically in both worlds, so they are carried
    across unchanged rather than inflated -- charging them at the write premium
    would manufacture savings the fix never delivered.
    """
    cached_region = int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
    capped_read = min(static_prefix_tokens, cached_region)
    rewritten = max(0, cached_region - capped_read)
    return (
        capped_read * RATE_CACHE_READ
        + rewritten * RATE_CACHE_WRITE_5M
        + int(usage.get("input_tokens") or 0) * RATE_INPUT
        + int(usage.get("output_tokens") or 0) * RATE_OUTPUT
    )


def normalize_body_for_content_digest(body: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the wire body with breakpoint-induced shape erased.

    LiteLLM's Anthropic adapter serializes a chat ``tool`` message two different
    ways depending on whether AgentFlow marked it with ``cache_control``: an
    unmarked result becomes ``tool_result.content = "<text>"``, a marked one
    becomes ``tool_result.content = [{"type": "text", "text": "<text>"}]`` so the
    marker has a block to attach to. The sliding prior-turn breakpoint moves
    forward one turn per request by design, so the *same* completed tool result
    legitimately changes shape from one request to the next without its content
    changing at all.

    Collapsing that single-text-block form back to a bare string separates the
    two questions the soak has to answer independently: did the rebuilt bytes
    drift (a real defect), or did a breakpoint merely move (expected)?
    """

    def collapse(value: Any) -> Any:
        if isinstance(value, dict):
            collapsed = {key: collapse(item) for key, item in value.items()}
            if collapsed.get("type") == "tool_result":
                content = collapsed.get("content")
                if (
                    isinstance(content, list)
                    and len(content) == 1
                    and isinstance(content[0], dict)
                    and content[0].get("type") == "text"
                    and set(content[0]) <= {"type", "text", "cache_control"}
                ):
                    collapsed["content"] = content[0].get("text")
            return collapsed
        if isinstance(value, list):
            return [collapse(item) for item in value]
        return value

    return collapse(body)


def relabel_system_blocks(digests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Correct the A1 label heuristic for the post-fix prompt shape.

    A1 labelled any ``system[]`` block containing ``<request_context>`` as the
    volatile runtime datetime block, because in the pre-fix shape that was the
    only thing wrapped that way. The datetime block no longer exists; the
    surviving wrapper belongs to the static session prefix, so carrying A1's
    label into this evidence file would assert something false.
    """
    for block in digests:
        if block["section"] == "system" and block["label"] == "runtime_context(datetime)":
            block["label"] = "session_system_prefix"
    return digests


def classify_divergence(raw: dict[str, Any] | None, normalized: dict[str, Any] | None) -> str:
    """Name what actually changed between two consecutive requests."""
    if raw is None:
        return "first_request"
    if raw["kind"] == "identical":
        return "identical"
    if raw["kind"] == "appended":
        return "appended"
    if normalized is not None and normalized["kind"] in ("identical", "appended"):
        # Content is byte-identical once breakpoint shape is normalized away:
        # the only thing that moved is the sliding prior-turn marker.
        return "breakpoint_migration"
    return "content_change"


def documented_boundary_sections(divergence: dict[str, Any] | None) -> bool:
    """Whether a first divergence sits where the design says it may.

    An ordinary turn must diverge only in ``messages`` -- appending the new turn.
    Any first divergence in ``tools`` or ``system[]`` is a cache-prefix break and
    a failure of the whole claim.
    """
    if divergence is None or divergence["kind"] == "identical":
        return True
    return divergence["section"] == "messages"


# --------------------------------------------------------------------------
# Tenant provisioning
# --------------------------------------------------------------------------


def assert_safe_tenant(tenant: str) -> None:
    """Refuse to touch a protected tenant, and require a scratch-shaped name."""
    normalized = tenant.strip().lower()
    if normalized in FORBIDDEN_TENANTS:
        raise SystemExit(f"refusing to run against protected tenant {tenant!r}")
    if not TENANT_NAME_RE.match(normalized):
        raise SystemExit(f"tenant {tenant!r} is not a valid scratch tenant name")
    if not normalized.startswith("a1soak_"):
        raise SystemExit(f"tenant {tenant!r} must start with 'a1soak_' so the soak can only ever use scratch databases")


async def provision_tenant(tenant: str) -> None:
    """Create + migrate + bootstrap the scratch tenant database."""
    from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
    from framework.database.connection import get_database, tenant_context
    from framework.database.tenant_provisioning import TenantProvisioner

    provisioner = TenantProvisioner()
    if not await provisioner.database_exists(tenant):
        await provisioner.create_database(tenant)
    await provisioner.run_migrations(tenant)
    async with tenant_context(tenant):
        database = await get_database()
        result = await bootstrap_tenant(database)
        if result.errors:
            raise SystemExit(f"tenant bootstrap failed: {result.errors}")


async def drop_tenant(tenant: str, dsn: str) -> None:
    """Drop the scratch database. Never reached for a protected tenant."""
    assert_safe_tenant(tenant)
    import asyncpg

    from framework.database.connection import close_database

    with contextlib.suppress(Exception):
        await close_database()
    connection = await asyncpg.connect(f"postgresql://{dsn}/postgres")
    try:
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
            tenant,
        )
        await connection.execute(f'DROP DATABASE IF EXISTS "{tenant}"')
    finally:
        await connection.close()


def load_runtime_modules() -> None:
    """Import agent implementations and tool modules, as a worker would."""
    from agents import register_agent_implementations
    from framework.tools.discovery import import_internal_tool_modules, import_tool_modules

    register_agent_implementations()
    import_internal_tool_modules()
    import_tool_modules("tools")


# --------------------------------------------------------------------------
# The soak
# --------------------------------------------------------------------------


@dataclass
class TurnResult:
    """Everything observed for one user turn."""

    turn: int
    label: str
    boundary: str | None
    history_message_count: int
    rebuild_ms: float
    requests: list[RequestRecord]
    success: bool
    error: str | None


async def resolve_agent_id(name: str) -> str:
    """Look up a bootstrapped agent's tenant-local id by name."""
    from sqlalchemy import text

    from framework.database.connection import get_async_session

    async with get_async_session() as session:
        agent_id = (await session.execute(text("SELECT id FROM agents WHERE name = :name"), {"name": name})).scalar()
    if agent_id is None:
        raise SystemExit(f"agent {name!r} is not present in the bootstrapped tenant")
    return str(agent_id)


async def assign_scratch_tool(agent_id: str) -> None:
    """Give the agent an explicit assignment row for the scratch tool.

    Written as a user-owned assignment (not ``system_default``) so the bootstrap
    convergence pass leaves it alone.
    """
    from sqlalchemy import text

    from framework.database.connection import get_async_session

    async with get_async_session() as session:
        tool_id = (
            await session.execute(text("SELECT id FROM tools WHERE name = :name"), {"name": "soak_ledger_dump"})
        ).scalar()
        if tool_id is None:
            raise SystemExit("scratch tool was not synced into the tenant catalog")
        await session.execute(
            text(
                "INSERT INTO agent_tools (agent_id, tool_id, is_active, assignment_source) "
                "VALUES (:agent_id, :tool_id, TRUE, 'user') "
                "ON CONFLICT (agent_id, tool_id) DO UPDATE SET is_active = TRUE"
            ),
            {"agent_id": agent_id, "tool_id": tool_id},
        )
        await session.commit()


async def run_soak(
    *,
    tenant: str,
    turns: int,
    cold_rebuild_turns: set[int],
    compaction_from_turn: int | None,
    compaction_pct: float,
) -> dict[str, Any]:
    """Drive the whole conversation and return the evidence payload."""
    from app.endpoints.chat_preparation import _resolve_checkpoint_window
    from framework.agents.agent import Agent
    from framework.agents.agent_factory import AgentFactory
    from framework.agents.history_rebuilder import invalidate_history_caches
    from framework.context.tool_context import service_principal_context
    from framework.database.connection import tenant_context
    from framework.prompts.system_context import conversation_summary_event
    from framework.services.conversation_service import ConversationService
    from tests.utils.cache_attribution import cache_control_positions, digest_body

    script = build_turn_script(turns)
    started_at = datetime.now(timezone.utc)
    turn_results: list[TurnResult] = []
    all_records: list[RequestRecord] = []
    request_index = 0
    compaction_applied_at: int | None = None

    # Both tenant scopes are needed and they are different contextvars:
    # ``tenant_context`` routes the database session, while the tool-context
    # tenant is what the history snapshot cache keys on and what the hydration
    # sweep reads. Binding only the first silently disables the snapshot cache.
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(tenant_context(tenant))
        stack.enter_context(service_principal_context(tenant))
        agent_id = await resolve_agent_id(MAIN_AGENT_NAME)
        await assign_scratch_tool(agent_id)
        agent = await AgentFactory.create_from_db(agent_id)
        conversation = await ConversationService.create_conversation(
            owner_user_id="soak_user",
            title="e2e cache soak",
            agent_id=agent_id,
        )
        conversation_id = conversation.id
        print(f"conversation {conversation_id} on tenant {tenant}")

        for turn_number, (label, user_text) in enumerate(script, start=1):
            boundary: str | None = None
            EVICTIONS.current_turn = turn_number

            if turn_number in cold_rebuild_turns:
                # Simulates a worker restart: the snapshot cache is gone and the
                # history must be rebuilt from raw parts. Reads must survive it.
                await invalidate_history_caches(conversation_id)
                boundary = "cold_rebuild"

            if compaction_from_turn is not None and turn_number == compaction_from_turn:
                agent.memory_manager.config.compaction_threshold_pct = compaction_pct
                compaction_applied_at = turn_number
                boundary = "compaction_threshold_lowered" if boundary is None else f"{boundary}+compaction_threshold"

            rebuild_start = time.perf_counter()
            conversation_row = await ConversationService.get_conversation(conversation_id)
            # Mirror the endpoint exactly: a persisted memory checkpoint windows
            # the parts query and its summary is prepended as the head message.
            # Skipping this would replay the full history after every compaction,
            # re-summarizing every turn and measuring the harness rather than the
            # product.
            checkpoint_min_seq, summary_text = _resolve_checkpoint_window(agent, conversation_row)
            history = await Agent._rebuild_llm_history_from_parts(
                conversation_id,
                parent_call_id=None,
                min_seq=checkpoint_min_seq,
                conversation=conversation_row if checkpoint_min_seq is None else None,
            )
            if summary_text:
                history.insert(0, {"role": "user", "content": conversation_summary_event(summary_text)})
            rebuild_ms = (time.perf_counter() - rebuild_start) * 1000.0

            # The agent mutates this list in place during the run (it appends
            # the live user message and every assistant/tool message), so the
            # rebuilt size has to be read before the run, not after.
            rebuilt_message_count = len(history)

            seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, 1)
            part = await ConversationService.add_user_message_part(
                conversation_id=conversation_id,
                content=user_text,
                seq=seq,
            )

            before = len(TAP.completed)
            success = True
            error: str | None = None
            try:
                async for event in agent.run(
                    input=user_text,
                    stream=True,
                    conversation_id=conversation_id,
                    message_id=part.id,
                    conversation_history=history,
                    history_preloaded=True,
                    initial_seq=seq,
                    user_turn_started_at=part.started_at,
                    model=MODEL,
                    temperature=TEMPERATURE,
                    max_tokens=MAX_TOKENS,
                    reasoning_effort="none",
                    enable_reflection=False,
                    selected_tools=["calculator", "soak_ledger_dump"],
                ):
                    if str(getattr(event, "type", "")).endswith("ERROR"):
                        success = False
                        error = str(getattr(event, "content", ""))[:400]
            except Exception as exc:  # noqa: BLE001 - a failed turn must not lose prior evidence
                success = False
                error = f"{type(exc).__name__}: {exc}"

            turn_records: list[RequestRecord] = []
            for leg, pending in enumerate(TAP.completed[before:], start=1):
                if pending.body is None:
                    continue
                request_index += 1
                digests = relabel_system_blocks(digest_body(pending.body))
                normalized = relabel_system_blocks(digest_body(normalize_body_for_content_digest(pending.body)))
                # LiteLLM normalizes Anthropic usage to OpenAI semantics:
                # ``prompt_tokens`` is the raw ``input_tokens`` PLUS both cache
                # counters (transformation.py adds each in turn). Anthropic's own
                # ``input_tokens`` is exclusive of them. Treating LiteLLM's
                # inclusive figure as the uncached remainder would double-count
                # every cached token and roughly halve the reported hit rate, so
                # the fresh-input figure is recovered by subtraction and stored
                # under Anthropic's own semantics -- matching the A1 evidence.
                prompt_total = int(pending.usage.get("prompt_tokens") or 0)
                cache_read = int(pending.usage.get("cache_read_input_tokens") or 0)
                cache_created = int(pending.usage.get("cache_creation_input_tokens") or 0)
                usage = {
                    "input_tokens": max(0, prompt_total - cache_read - cache_created),
                    "prompt_tokens_total": prompt_total,
                    "output_tokens": pending.usage.get("completion_tokens"),
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_created,
                }
                record = RequestRecord(
                    turn=turn_number,
                    request_index=request_index,
                    leg=leg,
                    execution_role=pending.execution_role,
                    usage=usage,
                    block_digests=digests,
                    normalized_digests=normalized,
                    cache_control=cache_control_positions(digests),
                    block_count=len(digests),
                    ttft_ms=_ms(pending.t_enter, pending.t_first_content),
                    pre_dispatch_ms=_ms(pending.t_enter, pending.t_dispatch),
                    provider_ttft_ms=_ms(pending.t_dispatch, pending.t_first_content),
                    history_message_count=len(pending.body.get("messages") or []),
                    boundary=boundary if leg == 1 else None,
                )
                turn_records.append(record)
                all_records.append(record)

            turn_results.append(
                TurnResult(
                    turn=turn_number,
                    label=label,
                    boundary=boundary,
                    history_message_count=rebuilt_message_count,
                    rebuild_ms=rebuild_ms,
                    requests=turn_records,
                    success=success,
                    error=error,
                )
            )
            _print_turn(turn_results[-1])

    return _build_evidence(
        tenant=tenant,
        conversation_id=conversation_id,
        started_at=started_at,
        turn_results=turn_results,
        records=all_records,
        cold_rebuild_turns=sorted(cold_rebuild_turns),
        compaction_applied_at=compaction_applied_at,
        compaction_pct=compaction_pct,
    )


def _ms(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return (end - start) * 1000.0


@dataclass
class EvictionLog:
    """Records every real hydration-eviction the runtime performs."""

    events: list[dict[str, Any]] = field(default_factory=list)
    current_turn: int = 0

    def install(self) -> None:
        """Wrap the real sweep and count the payloads it actually stubs.

        The sweep is instrumented rather than reimplemented, so the recorded
        boundary is exactly the edit the runtime made -- there is no second
        definition of "evicted" that could drift from the production one.
        """
        from framework.agents import hydration_retention
        from framework.agents.hydration_retention import _STUB_MARKER

        log = self
        original = hydration_retention.evict_stale_tool_results

        def tapped(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
            before = _count_stubs(history, _STUB_MARKER)
            result = original(history)
            after = _count_stubs(result, _STUB_MARKER)
            if after > before:
                log.events.append(
                    {
                        "turn": log.current_turn,
                        "newly_stubbed": after - before,
                        "total_stubs_after": after,
                    }
                )
            return result

        hydration_retention.evict_stale_tool_results = tapped
        # Both callers imported the symbol directly at import time, so their
        # bound references have to be replaced too -- otherwise the turn-start
        # sweep (agent) and the mid-tool-loop sweep (tool_executor) would keep
        # calling the untapped original and the boundary would go unrecorded.
        from framework.agents import agent as agent_module, tool_executor as tool_executor_module

        agent_module.evict_stale_tool_results = tapped
        tool_executor_module.evict_stale_tool_results = tapped


def _count_stubs(history: list[dict[str, Any]], marker: str) -> int:
    return sum(
        1 for message in history if isinstance(message.get("content"), str) and message["content"].startswith(marker)
    )


EVICTIONS = EvictionLog()


def _print_turn(result: TurnResult) -> None:
    marker = f" [{result.boundary}]" if result.boundary else ""
    status = "" if result.success else f" FAILED: {result.error}"
    print(f"turn {result.turn:>2} {result.label:<16} history={result.history_message_count:>3}{marker}{status}")
    for record in result.requests:
        usage = record.usage
        print(
            f"    req {record.request_index:>3} leg{record.leg} "
            f"read={usage['cache_read_input_tokens']:>7} "
            f"create={usage['cache_creation_input_tokens']:>7} "
            f"input={usage['input_tokens']:>6} "
            f"hit={hit_rate(usage) * 100:>5.1f}% "
            f"ttft={record.ttft_ms or 0:>7.0f}ms (pre={record.pre_dispatch_ms or 0:>6.0f}ms)"
        )


# --------------------------------------------------------------------------
# Evidence assembly
# --------------------------------------------------------------------------


def _static_prefix_tokens(records: list[RequestRecord]) -> int:
    """Estimate the pre-fix read ceiling: the smallest steady read observed.

    In the pre-fix world reads were pinned at exactly the tools + static
    ``system[0]`` prefix. The first request of a conversation writes that prefix
    rather than reading it, so the ceiling is the smallest non-zero read the run
    ever reported.
    """
    reads = [int(r.usage.get("cache_read_input_tokens") or 0) for r in records]
    non_zero = [value for value in reads if value > 0]
    return min(non_zero) if non_zero else 0


def _build_evidence(
    *,
    tenant: str,
    conversation_id: str,
    started_at: datetime,
    turn_results: list[TurnResult],
    records: list[RequestRecord],
    cold_rebuild_turns: list[int],
    compaction_applied_at: int | None,
    compaction_pct: float,
) -> dict[str, Any]:
    from tests.utils.cache_attribution import first_divergence

    static_prefix = _static_prefix_tokens(records)

    attribution: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        divergence = None if index == 0 else first_divergence(records[index - 1].block_digests, record.block_digests)
        normalized_divergence = (
            None if index == 0 else first_divergence(records[index - 1].normalized_digests, record.normalized_digests)
        )
        attribution.append(
            {
                "divergence_kind": classify_divergence(divergence, normalized_divergence),
                "first_divergence_normalized": normalized_divergence,
                "request_index": record.request_index,
                "turn": record.turn,
                "leg": record.leg,
                "boundary": record.boundary,
                "cache_read_input_tokens": record.usage["cache_read_input_tokens"],
                "cache_creation_input_tokens": record.usage["cache_creation_input_tokens"],
                "input_tokens": record.usage["input_tokens"],
                "hit_rate": round(hit_rate(record.usage), 4),
                "ttft_ms": record.ttft_ms,
                "pre_dispatch_ms": record.pre_dispatch_ms,
                "provider_ttft_ms": record.provider_ttft_ms,
                "wire_message_count": record.history_message_count,
                "first_divergence_vs_previous": divergence,
                "divergence_within_contract": documented_boundary_sections(divergence),
            }
        )

    actual_cost = sum(request_cost(r.usage) for r in records)
    counterfactual_cost = sum(prefix_cost(r.usage, static_prefix) for r in records)

    total_reads = sum(int(r.usage.get("cache_read_input_tokens") or 0) for r in records)
    total_uncached = sum(uncached_input(r.usage) for r in records)

    violations = [row for row in attribution if not row["divergence_within_contract"]]

    reads_by_turn: dict[int, int] = {}
    for record in records:
        reads_by_turn[record.turn] = max(
            reads_by_turn.get(record.turn, 0), int(record.usage.get("cache_read_input_tokens") or 0)
        )

    cold_rebuild_findings = []
    for turn in cold_rebuild_turns:
        before = reads_by_turn.get(turn - 1)
        after = reads_by_turn.get(turn)
        cold_rebuild_findings.append(
            {
                "turn": turn,
                "peak_read_previous_turn": before,
                "peak_read_this_turn": after,
                "reads_survived": bool(before is not None and after is not None and after >= before),
            }
        )

    return {
        "experiment": "E2E live prompt-cache soak through the real AgentFlow runtime",
        "run": {
            "model": MODEL,
            "head_sha": _head_sha(),
            "tenant": tenant,
            "conversation_id": conversation_id,
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "script": "scripts/experiments/e2e_cache_soak.py",
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "turns": len(turn_results),
            "provider_requests": len(records),
            "cold_rebuild_turns": cold_rebuild_turns,
            "compaction_applied_at_turn": compaction_applied_at,
            "compaction_threshold_pct": compaction_pct if compaction_applied_at else None,
        },
        "layers_exercised": [
            "ConversationService.create_conversation / reserve_conversation_part_seq_block / add_user_message_part",
            "Agent._rebuild_llm_history_from_parts (history_rebuilder.rebuild: snapshot cache, delta/full cursors)",
            "history_rebuilder.stamp_user_message rendering from each part's persisted started_at",
            "AgentFactory.create_from_db_by_name -> real MainAgent with real DB prompt blocks and tool catalog",
            "Agent._do full turn loop: prompt assembly, tool loop, ToolExecutor, hydration eviction, compaction",
            "framework.llm.litellm_service.LiteLLMService.create_chat_completion (streaming) with the real "
            "Anthropic cache breakpoint application",
        ],
        "layers_stubbed": [
            "HTTP/SSE endpoint layer and Auth0 authentication (a service principal is bound directly)",
            "the SPA and its request-shaped inputs (attachments, client timezone, selections)",
        ],
        "totals": {
            "cache_read_input_tokens": total_reads,
            "uncached_input_tokens": total_uncached,
            "realized_hit_rate": round(total_reads / (total_reads + total_uncached), 4)
            if (total_reads + total_uncached)
            else 0.0,
            "static_prefix_tokens_estimate": static_prefix,
            "actual_cost_usd": round(actual_cost, 6),
            "prefix_counterfactual_cost_usd": round(counterfactual_cost, 6),
            "savings_usd": round(counterfactual_cost - actual_cost, 6),
            "savings_pct": round((1 - actual_cost / counterfactual_cost) * 100, 2) if counterfactual_cost else 0.0,
        },
        "boundary_findings": {
            "cold_rebuilds": cold_rebuild_findings,
            "hydration_evictions": EVICTIONS.events,
            "divergence_kind_counts": Counter(row["divergence_kind"] for row in attribution),
            "content_change_requests": [
                {
                    "request_index": row["request_index"],
                    "turn": row["turn"],
                    "leg": row["leg"],
                    "boundary": row["boundary"],
                    "first_divergence": row["first_divergence_vs_previous"],
                }
                for row in attribution
                if row["divergence_kind"] == "content_change"
            ],
            "attribution_violations": violations,
        },
        "turns": [
            {
                "turn": result.turn,
                "label": result.label,
                "boundary": result.boundary,
                "rebuilt_history_message_count": result.history_message_count,
                "rebuild_ms": round(result.rebuild_ms, 2),
                "provider_requests": len(result.requests),
                "success": result.success,
                "error": result.error,
            }
            for result in turn_results
        ],
        "attribution_table": attribution,
        "requests": [
            {
                "request_index": record.request_index,
                "turn": record.turn,
                "leg": record.leg,
                "execution_role": record.execution_role,
                "usage": record.usage,
                "ttft_ms": record.ttft_ms,
                "pre_dispatch_ms": record.pre_dispatch_ms,
                "provider_ttft_ms": record.provider_ttft_ms,
                "cache_control_positions": record.cache_control,
                "block_count": record.block_count,
                "block_digests": record.block_digests,
                "normalized_block_digests": record.normalized_digests,
            }
            for record in records
        ],
    }


def _head_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (subprocess.CalledProcessError, OSError):
        return "unknown"


def assert_registry_rates() -> None:
    """Fail loudly if litellm's registry no longer matches the pinned rates."""
    import litellm

    info = litellm.model_cost.get(PROVIDER_MODEL) or {}
    expected = {
        "input_cost_per_token": RATE_INPUT,
        "output_cost_per_token": RATE_OUTPUT,
        "cache_read_input_token_cost": RATE_CACHE_READ,
        "cache_creation_input_token_cost": RATE_CACHE_WRITE_5M,
    }
    drift = {key: (info.get(key), value) for key, value in expected.items() if info.get(key) != value}
    if drift:
        raise SystemExit(f"litellm registry rates drifted from the pinned cost model: {drift}")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


async def _amain(args: argparse.Namespace) -> int:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 2

    assert_registry_rates()
    register_scratch_tool()
    load_runtime_modules()
    TAP.install()
    EVICTIONS.install()

    await provision_tenant(args.tenant)
    try:
        evidence = await run_soak(
            tenant=args.tenant,
            turns=args.turns,
            cold_rebuild_turns=set(args.cold_rebuild_turns),
            compaction_from_turn=args.compaction_from_turn,
            compaction_pct=args.compaction_pct,
        )
    finally:
        if not args.keep_database:
            await drop_tenant(args.tenant, args.pg)
            print(f"dropped scratch database {args.tenant}")

    output_dir = REPO_ROOT / "docs" / "evidence"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"e2e-cache-soak-{datetime.now(timezone.utc).date().isoformat()}.json"
    output_path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")

    _print_summary(evidence)
    print(f"\nwrote {output_path.relative_to(REPO_ROOT)}")

    violations = evidence["boundary_findings"]["attribution_violations"]
    survived = all(item["reads_survived"] for item in evidence["boundary_findings"]["cold_rebuilds"])
    if violations:
        print(f"\nFAIL: {len(violations)} request(s) diverged first outside messages[]", file=sys.stderr)
        return 1
    if not survived:
        print("\nFAIL: cache reads did not survive a cold rebuild", file=sys.stderr)
        return 1
    return 0


def _print_summary(evidence: dict[str, Any]) -> None:
    totals = evidence["totals"]
    print("\n=== totals ===")
    print(f"  realized hit rate      : {totals['realized_hit_rate'] * 100:.1f}%")
    print(f"  cache reads            : {totals['cache_read_input_tokens']:,}")
    print(f"  uncached input         : {totals['uncached_input_tokens']:,}")
    print(f"  actual cost            : ${totals['actual_cost_usd']:.4f}")
    print(f"  pre-fix counterfactual : ${totals['prefix_counterfactual_cost_usd']:.4f}")
    print(f"  savings                : ${totals['savings_usd']:.4f} ({totals['savings_pct']:.1f}%)")
    print("\n=== cold rebuild boundaries ===")
    for item in evidence["boundary_findings"]["cold_rebuilds"]:
        verdict = "reads survived" if item["reads_survived"] else "READS RESET"
        print(
            f"  turn {item['turn']:>2}: {item['peak_read_previous_turn']} -> {item['peak_read_this_turn']}  {verdict}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="End-to-end live prompt-cache soak")
    parser.add_argument("--tenant", default=f"a1soak_{datetime.now(timezone.utc).strftime('%Y%m%d')}")
    parser.add_argument("--pg", default="postgres:postgres@localhost:5432")
    parser.add_argument("--redis-url", default="redis://localhost:6379/15")
    parser.add_argument("--turns", type=int, default=DEFAULT_TURNS)
    parser.add_argument("--cold-rebuild-turns", type=int, nargs="*", default=[6, 11])
    parser.add_argument("--compaction-from-turn", type=int, default=None)
    parser.add_argument("--compaction-pct", type=float, default=11.0)
    parser.add_argument("--keep-database", action="store_true")
    args = parser.parse_args()

    # Must happen before the first framework import: ``config.settings``
    # snapshots these at import time.
    assert_safe_tenant(args.tenant)
    os.environ["TENANT"] = args.tenant
    os.environ["DATABASE_URL"] = f"postgresql+asyncpg://{args.pg}/{args.tenant}"
    # Budget enforcement is fail-closed on Redis: without it every LLM request
    # is refused before dispatch, so the soak would measure nothing.
    os.environ.setdefault("REDIS_URL", args.redis_url)

    return asyncio.run(_amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
