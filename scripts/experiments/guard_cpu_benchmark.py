#!/usr/bin/env python
"""Measure the pre-dispatch context guard's serial CPU cost before TTFT.

Question
--------
``Agent._ensure_provider_context_budget`` runs on EVERY stream open -- once per
tool-loop iteration, not once per turn -- and each run awaits
``ConversationMemoryManager.count_outbound_context_tokens``, which tokenizes the
whole outbound history with LiteLLM's token counter plus a tools-schema delta
pass. Separately, the turn-start memory pass runs ``_count_message_tokens`` over
the system prefix / recent tail. All of it is serial CPU spent *before* the
first provider byte is requested, on a codebase whose known bottleneck is TTFT
with heavy tool payloads.

The per-message memo (``_per_message_token_counts``) only fires for messages
whose key set is a subset of ``{role, content, _seq}``. Tool results carry
``tool_call_id``/``name``, assistant tool-call turns carry ``tool_calls`` and
``thinking_blocks``/``reasoning_content``, so in an agentic history the majority
of bytes are re-tokenized on every single guard evaluation. This script
quantifies exactly that.

Method
------
Synthetic histories at 10/25/50/100/200 messages with agentic composition
(60% tool results at 2-12k chars keyed by ``tool_call_id``, 20% assistant
tool-call turns with ``thinking_blocks`` + ``reasoning_content``, 20% plain
user/assistant text turns), every user turn stamped through the real
``stamp_user_message`` so the shapes match production bytes. Every message
carries a ``_seq``. A 25-tool schema array rides along, as the guard passes
``tools=`` on every call.

For each size we measure, with ``time.perf_counter`` over ``--iterations``
timed runs after a warmup run:

* ``count_outbound_context_tokens`` COLD  -- fresh manager, empty memo.
* ``count_outbound_context_tokens`` WARM  -- same manager, memo populated.
* ``_count_message_tokens``               -- the turn-start trigger path.
* the projected per-turn overhead of a 5-iteration tool loop
  (5 guard evaluations + 1 turn-start count).

The warm run is additionally instrumented (outside the timed loop) by counting
calls into ``_count_message_tokens`` from ``_per_message_token_counts``, which
is the exact number of messages that re-tokenize despite a populated memo.

Usage
-----
    uv run python scripts/experiments/guard_cpu_benchmark.py
    uv run python scripts/experiments/guard_cpu_benchmark.py --sizes 10,100 --iterations 20

Prints a table and, with ``--json PATH``, writes the raw numbers. Purely local:
no network, no database, no provider calls. Content is synthetic filler; only
sizes and timings are reported.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from framework.agents import conversation_memory  # noqa: E402
from framework.agents.conversation_memory import ConversationMemoryManager  # noqa: E402
from framework.agents.history_rebuilder import stamp_user_message  # noqa: E402
from framework.agents.message_seq import SEQ_KEY  # noqa: E402

MODEL = "anthropic/claude-sonnet-4-6"
HISTORY_SIZES = (10, 25, 50, 100, 200)
TOOL_SCHEMA_COUNT = 25
TOOL_LOOP_ITERATIONS = 5
SEED = 20260823

# Judgment thresholds on the WARM guard at 100 messages, from the task brief.
YELLOW_MS = 25.0
RED_MS = 75.0

_LOREM = (
    "shipment lane carrier tender accessorial detention demurrage consignee "
    "origin destination appointment dwell exception milestone eta reconciliation "
    "invoice audit variance benchmark quote contract volume tender_reject "
)

# A fixed instant so stamped user turns render byte-identical across runs.
FIXED_SENT_AT = datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc)


def _filler(rng: random.Random, chars: int) -> str:
    """Deterministic pseudo-prose of approximately ``chars`` characters."""
    words = _LOREM.split()
    out: list[str] = []
    size = 0
    while size < chars:
        word = words[rng.randrange(len(words))]
        out.append(word)
        size += len(word) + 1
    return " ".join(out)


def _tool_result_message(rng: random.Random, seq: int) -> dict[str, Any]:
    payload = {
        "status": "ok",
        "rows": [
            {"lane": f"L{rng.randrange(1000):04d}", "note": _filler(rng, 180)} for _ in range(rng.randrange(4, 12))
        ],
        "summary": _filler(rng, rng.randrange(1800, 11_000)),
    }
    return {
        "role": "tool",
        "tool_call_id": f"toolu_{seq:06d}",
        "name": "lookup_shipment",
        "content": json.dumps(payload, ensure_ascii=False),
        SEQ_KEY: seq,
    }


def _assistant_tool_call_message(rng: random.Random, seq: int) -> dict[str, Any]:
    thinking = _filler(rng, rng.randrange(600, 2400))
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"toolu_{seq + 1:06d}",
                "type": "function",
                "function": {
                    "name": "lookup_shipment",
                    "arguments": json.dumps({"lane": f"L{rng.randrange(1000):04d}", "window_days": 30}),
                },
            }
        ],
        "thinking_blocks": [
            {"type": "thinking", "thinking": thinking, "signature": f"sig_{seq:06d}"},
        ],
        "reasoning_content": thinking,
        SEQ_KEY: seq,
    }


def _user_message(rng: random.Random, seq: int) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "user",
        "content": _filler(rng, rng.randrange(120, 700)),
        SEQ_KEY: seq,
    }
    # Real production bytes: every rebuilt user turn carries the <sent_at/> anchor.
    stamp_user_message(message, FIXED_SENT_AT)
    return message


def _assistant_text_message(rng: random.Random, seq: int) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": _filler(rng, rng.randrange(300, 1600)),
        SEQ_KEY: seq,
    }


def build_history(size: int, *, seed: int = SEED) -> list[dict[str, Any]]:
    """Build a deterministic agentic history of ``size`` messages.

    Composition target: 60% tool results, 20% assistant tool-call turns,
    20% plain user/assistant text. Laid out as repeating agentic blocks so the
    ordering is provider-valid (assistant tool_calls immediately followed by
    their tool results).
    """
    rng = random.Random(seed)
    history: list[dict[str, Any]] = []
    seq = 1
    text_toggle = 0
    while len(history) < size:
        # One block: user turn, assistant tool-call turn, 3 tool results,
        # assistant text answer  => 6 msgs, 3 tool (50%)... top up tool results
        # to hit the 60/20/20 split over the block below.
        history.append(_user_message(rng, seq))
        seq += 1
        for _ in range(2):
            if len(history) >= size:
                break
            history.append(_assistant_tool_call_message(rng, seq))
            seq += 2
            for _ in range(3):
                if len(history) >= size:
                    break
                history.append(_tool_result_message(rng, seq))
                seq += 1
        if len(history) >= size:
            break
        if text_toggle % 2 == 0:
            history.append(_assistant_text_message(rng, seq))
        else:
            history.append(_user_message(rng, seq))
        text_toggle += 1
        seq += 1
    return history[:size]


def composition(history: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"tool_result": 0, "assistant_tool_call": 0, "text": 0}
    for message in history:
        if message.get("role") == "tool":
            counts["tool_result"] += 1
        elif message.get("tool_calls"):
            counts["assistant_tool_call"] += 1
        else:
            counts["text"] += 1
    return counts


def build_tool_schemas(count: int = TOOL_SCHEMA_COUNT, *, seed: int = SEED) -> list[dict[str, Any]]:
    rng = random.Random(seed + 1)
    tools: list[dict[str, Any]] = []
    for index in range(count):
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": f"tool_{index:02d}_lookup",
                    "description": _filler(rng, 240),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "identifier": {"type": "string", "description": _filler(rng, 90)},
                            "window_days": {"type": "integer", "description": _filler(rng, 70)},
                            "include_details": {"type": "boolean", "description": _filler(rng, 60)},
                        },
                        "required": ["identifier"],
                    },
                },
            }
        )
    return tools


def memoizable_message_count(history: list[dict[str, Any]]) -> int:
    """Messages the shipped memo key-set allowlist accepts."""
    return sum(1 for message in history if conversation_memory._token_count_memo_key(message, MODEL) is not None)


def count_warm_retokenizations(
    manager: ConversationMemoryManager,
    history: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> int:
    """Count messages that re-tokenize on a WARM guard evaluation.

    Wraps the module-level ``_count_message_tokens`` that
    ``_per_message_token_counts`` calls, so the counter is the exact number of
    per-message tokenizations the memo failed to serve. Runs outside the timed
    loop; the wrapper is removed before returning.
    """
    calls = 0
    original = conversation_memory._count_message_tokens

    def counting(messages: list[dict[str, Any]], model: str) -> int:
        nonlocal calls
        if len(messages) == 1:
            calls += 1
        return original(messages, model)

    conversation_memory._count_message_tokens = counting
    try:
        asyncio.run(manager.count_outbound_context_tokens(history, tools=tools, model=MODEL))
    finally:
        conversation_memory._count_message_tokens = original
    return calls


def _time_async(factory: Any, iterations: int) -> list[float]:
    """Run ``factory()`` (a zero-arg coroutine factory) once as warmup, then time it."""

    async def _run() -> list[float]:
        await factory()
        samples: list[float] = []
        for _ in range(iterations):
            start = time.perf_counter()
            await factory()
            samples.append((time.perf_counter() - start) * 1000.0)
        return samples

    return asyncio.run(_run())


def _time_sync(call: Any, iterations: int) -> list[float]:
    call()
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        call()
        samples.append((time.perf_counter() - start) * 1000.0)
    return samples


def measure_size(
    size: int,
    tools: list[dict[str, Any]],
    iterations: int,
) -> dict[str, Any]:
    history = build_history(size)

    # COLD: a fresh manager per timed run so the memo starts empty every time.
    async def _cold() -> None:
        manager = ConversationMemoryManager()
        await manager.count_outbound_context_tokens(history, tools=tools, model=MODEL)

    cold_samples = _time_async(_cold, iterations)

    # WARM: one manager, memo populated by the warmup run and reused.
    warm_manager = ConversationMemoryManager()

    async def _warm() -> None:
        await warm_manager.count_outbound_context_tokens(history, tools=tools, model=MODEL)

    warm_samples = _time_async(_warm, iterations)

    trigger_samples = _time_sync(
        lambda: conversation_memory._count_message_tokens(history, MODEL),
        iterations,
    )

    # Component split, measured on the same warm manager.
    async def _tools_only() -> None:
        await asyncio.to_thread(conversation_memory._litellm_token_counter, model=MODEL, messages=[], tools=tools)

    tools_samples = _time_async(_tools_only, iterations)

    retokenized = count_warm_retokenizations(ConversationMemoryManager(), history, tools)
    warm_retokenized = count_warm_retokenizations(warm_manager, history, tools)
    total_tokens = asyncio.run(warm_manager.count_outbound_context_tokens(history, tools=tools, model=MODEL))

    warm_ms = statistics.median(warm_samples)
    trigger_ms = statistics.median(trigger_samples)
    return {
        "messages": size,
        "composition": composition(history),
        "chars": sum(len(str(m.get("content") or "")) for m in history),
        "outbound_tokens": total_tokens,
        "memoizable_messages": memoizable_message_count(history),
        "cold_calls_first_pass": retokenized,
        "warm_retokenized_messages": warm_retokenized,
        "cold_ms_median": statistics.median(cold_samples),
        "cold_ms_mean": statistics.fmean(cold_samples),
        "warm_ms_median": warm_ms,
        "warm_ms_mean": statistics.fmean(warm_samples),
        "warm_ms_p95": sorted(warm_samples)[max(0, int(len(warm_samples) * 0.95) - 1)],
        "trigger_ms_median": trigger_ms,
        "tools_delta_ms_median": statistics.median(tools_samples),
        "per_message_ms_median": max(0.0, warm_ms - statistics.median(tools_samples)),
        "tool_loop_ms": TOOL_LOOP_ITERATIONS * warm_ms + trigger_ms,
        "iterations": iterations,
    }


def verdict_for(rows: list[dict[str, Any]]) -> tuple[str, float | None]:
    reference = next((row for row in rows if row["messages"] == 100), None)
    if reference is None:
        return "UNKNOWN (no 100-message row measured)", None
    warm_ms = reference["warm_ms_median"]
    if warm_ms > RED_MS:
        return "RED", warm_ms
    if warm_ms > YELLOW_MS:
        return "YELLOW", warm_ms
    return "GREEN", warm_ms


def render_table(rows: list[dict[str, Any]]) -> str:
    header = (
        f"{'msgs':>5} {'tokens':>9} {'cold ms':>9} {'warm ms':>9} {'warm p95':>9} "
        f"{'re-tok':>7} {'memoiz':>7} {'trigger ms':>11} {'5-loop ms':>10}"
    )
    lines = [header, "-" * len(header)]
    for row in rows:
        lines.append(
            f"{row['messages']:>5} {row['outbound_tokens']:>9,} {row['cold_ms_median']:>9.1f} "
            f"{row['warm_ms_median']:>9.1f} {row['warm_ms_p95']:>9.1f} "
            f"{row['warm_retokenized_messages']:>7} {row['memoizable_messages']:>7} "
            f"{row['trigger_ms_median']:>11.1f} {row['tool_loop_ms']:>10.1f}"
        )
    return "\n".join(lines)


def render_profile(rows: list[dict[str, Any]]) -> str:
    header = f"{'msgs':>5} {'warm ms':>9} {'tools delta ms':>15} {'per-message ms':>15} {'tools share':>12}"
    lines = [header, "-" * len(header)]
    for row in rows:
        warm = row["warm_ms_median"] or 1e-9
        lines.append(
            f"{row['messages']:>5} {row['warm_ms_median']:>9.1f} {row['tools_delta_ms_median']:>15.1f} "
            f"{row['per_message_ms_median']:>15.1f} {row['tools_delta_ms_median'] / warm:>11.0%}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default=",".join(str(size) for size in HISTORY_SIZES))
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--json", dest="json_path", default=None)
    args = parser.parse_args()

    sizes = [int(part) for part in args.sizes.split(",") if part.strip()]
    if args.iterations < 20:
        parser.error("--iterations must be >= 20")

    tools = build_tool_schemas()
    rows = [measure_size(size, tools, args.iterations) for size in sizes]

    verdict, warm_at_100 = verdict_for(rows)

    print(f"model={MODEL} tools={TOOL_SCHEMA_COUNT} iterations={args.iterations} seed={SEED}")
    print()
    print(render_table(rows))
    print()
    print("Where the warm time goes (tools-schema delta vs per-message counting):")
    print(render_profile(rows))
    print()
    for row in rows:
        comp = row["composition"]
        print(
            f"  {row['messages']:>3} msgs: tool_result={comp['tool_result']} "
            f"assistant_tool_call={comp['assistant_tool_call']} text={comp['text']} "
            f"memo-eligible={row['memoizable_messages']} re-tokenized-warm={row['warm_retokenized_messages']}"
        )
    print()
    print(f"VERDICT: {verdict}" + (f" (warm guard at 100 messages = {warm_at_100:.1f} ms)" if warm_at_100 else ""))
    print(f"  thresholds: YELLOW > {YELLOW_MS:.0f} ms, RED > {RED_MS:.0f} ms")

    if args.json_path:
        payload = {
            "model": MODEL,
            "tool_schema_count": TOOL_SCHEMA_COUNT,
            "iterations": args.iterations,
            "seed": SEED,
            "tool_loop_iterations": TOOL_LOOP_ITERATIONS,
            "rows": rows,
            "verdict": verdict,
        }
        Path(args.json_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {args.json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
