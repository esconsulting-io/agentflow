#!/usr/bin/env python
"""Model the dollar savings of AgentFlow's history prompt-cache fix.

Question
--------
Experiment A1 proved the *mechanism*: with the trailing request-scoped runtime
datetime system message in place (arm A), Anthropic ``cache_read_input_tokens``
stays FLAT at the static tools+system prefix on every request while
``cache_creation_input_tokens`` grows with the history. With the stamped shape
(arm S) reads grow turn over turn. This script converts that mechanism into
money: what does a conversation cost before and after, per profile and model?

Rates
-----
Every rate comes from the model registry via ``get_model_spec(...)`` and is
applied through the shipped billing function
``framework.billing.pricing.compute_cost`` -- no invented numbers. The rate
table used for each model is printed and written into the report.

Two TTL classes matter, both shipped defaults from
``framework/llm/_prompt_cache.py``:

* static tools+system prefix -- ``1h`` TTL. ``compute_cost`` prices a 1h
  Anthropic cache write at 2x the input rate.
* history breakpoints        -- ``5m`` TTL, priced at the registry
  ``cache_write`` rate (1.25x input for both models modelled here).

Worlds
------
PRE-FIX  (measured arm-A behaviour): ``read`` is pinned at the static prefix on
         every request; the whole growing history is re-written at the 5m
         cache-write rate every request and never read back.
POST-FIX (measured arm-S behaviour): each byte is written once at the 5m rate
         and read at the cached rate on every later request, subject to a
         two-request write-visibility lag (A1 observation 4) and the 5m TTL.

Both worlds carry the ``<sent_at/>`` stamp the fix added to every user turn;
its token cost is measured here with the same LiteLLM counter dispatch uses.

Usage
-----
    uv run python scripts/experiments/cache_savings_model.py
    uv run python scripts/experiments/cache_savings_model.py --out /dev/stdout

Writes ``docs/evidence/cache-savings-model-2026-08-23.md``. Purely local
arithmetic: no network, no database, no provider calls.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from framework.agents.hydration_retention import (  # noqa: E402
    EVICTION_SIZE_THRESHOLD,
    HYDRATION_TTL_USER_TURNS,
)
from framework.billing.pricing import compute_cost  # noqa: E402
from framework.llm.model_registry import get_model_spec  # noqa: E402

DOC_DATE = "2026-08-23"
DEFAULT_OUT = REPO_ROOT / "docs" / "evidence" / f"cache-savings-model-{DOC_DATE}.md"
A1_MEASURED_ARMS = REPO_ROOT / "scripts" / "experiments" / "fixtures" / f"a1-measured-arms-{DOC_DATE}.json"

MODELS = ("anthropic/claude-sonnet-4-6", "anthropic/claude-haiku-4-5-20251001")
TURNS = 25

# A1 observation 4: "Every observed hit came from a write made at least two
# requests earlier, never from the immediately preceding request."
WRITE_VISIBILITY_LAG_REQUESTS = 2

# Measured in A1: the static tools+system prefix priced at 10,325 tokens for a
# 45,918-char system prompt plus 3 tool schemas. Rounded to the brief's 10k.
STATIC_PREFIX_TOKENS = 10_000

# Characters per token used only to check a modelled tool result against the
# eviction policy's CHARACTER threshold. Conservative for JSON tool payloads.
CHARS_PER_TOKEN = 4

EVICTION_STUB_TOKENS = 40


@dataclass(frozen=True)
class Profile:
    """One conversation shape, modelled per provider request."""

    key: str
    label: str
    tool_calls_per_turn: int
    tool_result_tokens: int
    user_tokens: int
    answer_tokens: int
    assistant_tool_call_tokens: int = 0
    eviction: bool = False
    turns: int = TURNS
    static_prefix_tokens: int = STATIC_PREFIX_TOKENS

    @property
    def requests_per_turn(self) -> int:
        return self.tool_calls_per_turn + 1


PROFILES = (
    Profile(
        key="light_chat",
        label="light chat (300-token turns, no tools)",
        tool_calls_per_turn=0,
        tool_result_tokens=0,
        user_tokens=150,
        answer_tokens=150,
    ),
    Profile(
        key="agentic",
        label="agentic (3 tool calls/turn, ~2k tokens/result)",
        tool_calls_per_turn=3,
        tool_result_tokens=2_000,
        user_tokens=150,
        answer_tokens=250,
        assistant_tool_call_tokens=100,
    ),
    Profile(
        key="heavy_research",
        label="heavy research (6 tool calls/turn, ~5k tokens/result, eviction on)",
        tool_calls_per_turn=6,
        tool_result_tokens=5_000,
        user_tokens=150,
        answer_tokens=400,
        assistant_tool_call_tokens=100,
        eviction=True,
    ),
)


@dataclass
class Segment:
    """A contiguous run of history tokens that shares an invalidation fate."""

    turn: int
    kind: str
    tokens: int


@dataclass
class Request:
    """One provider request: its size and what changed since the last one."""

    turn: int
    index: int
    total_tokens: int
    increment_tokens: int
    # Whether the content added since the previous request lands UNDER the
    # moving history breakpoint (AgentFlow anchors it on the most recent
    # completed tool result). Covered content is written; uncovered content --
    # the fresh user message that opens a turn -- rides uncached and is written
    # on a later request. Both are visible in the measured A1 arm-S legs: the
    # tool_call leg that opens a turn bills 74-80 uncached input tokens (the
    # user message) while every answer leg bills 5.
    increment_covered_by_breakpoint: bool = True
    invalidation_offset: int | None = None


@dataclass
class Charge:
    """Token buckets billed for one request."""

    cached_tokens: int = 0
    write_5m_tokens: int = 0
    write_1h_tokens: int = 0
    uncached_tokens: int = 0


@dataclass
class WorldResult:
    charges: list[Charge] = field(default_factory=list)
    per_turn_cost: list[float] = field(default_factory=list)

    @property
    def total_cost(self) -> float:
        return sum(self.per_turn_cost)

    def totals(self) -> dict[str, int]:
        return {
            "cached_tokens": sum(c.cached_tokens for c in self.charges),
            "write_5m_tokens": sum(c.write_5m_tokens for c in self.charges),
            "write_1h_tokens": sum(c.write_1h_tokens for c in self.charges),
            "uncached_tokens": sum(c.uncached_tokens for c in self.charges),
        }


def stamp_tokens(model: str) -> int:
    """Token cost of the ``<sent_at/>`` anchor the fix adds to each user turn.

    Measured with the same LiteLLM counter the dispatch path uses, as the
    delta between a stamped and unstamped user message.
    """
    from datetime import datetime, timezone

    from framework.agents.conversation_memory import _count_message_tokens
    from framework.agents.history_rebuilder import stamp_user_message

    body = "Which lanes missed their appointment window last week?"
    plain = {"role": "user", "content": body}
    stamped = {"role": "user", "content": body}
    stamp_user_message(stamped, datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc))
    return _count_message_tokens([stamped], model) - _count_message_tokens([plain], model)


def build_requests(profile: Profile, *, stamp_cost: int) -> list[Request]:
    """Expand a profile into its provider-request stream over ``turns`` turns.

    History is tracked as segments so the eviction rewrite can be located at a
    token offset: prompt caching is strictly prefix-ordered, so rewriting an
    old tool result invalidates every cached byte after it.
    """
    segments: list[Segment] = []
    requests: list[Request] = []
    previous_total = profile.static_prefix_tokens
    request_index = 0

    def history_tokens() -> int:
        return sum(segment.tokens for segment in segments)

    for turn in range(1, profile.turns + 1):
        invalidation_offset: int | None = None
        if profile.eviction and turn > HYDRATION_TTL_USER_TURNS:
            # Results whose turn is separated from the tail by >= 3 user turns
            # are rewritten to stubs, in place, at the front of the live window.
            evicted_turn = turn - HYDRATION_TTL_USER_TURNS
            offset = profile.static_prefix_tokens
            hit = False
            for segment in segments:
                if segment.kind == "tool_result" and segment.turn == evicted_turn:
                    if not hit:
                        invalidation_offset = offset
                        hit = True
                    segment.tokens = EVICTION_STUB_TOKENS
                    segment.kind = "eviction_stub"
                offset += segment.tokens

        segments.append(Segment(turn, "user", profile.user_tokens + stamp_cost))

        for leg in range(profile.tool_calls_per_turn):
            request_index += 1
            total = profile.static_prefix_tokens + history_tokens()
            requests.append(
                Request(
                    turn=turn,
                    index=request_index,
                    total_tokens=total,
                    increment_tokens=max(0, total - previous_total),
                    # The first leg of a turn carries the fresh user message,
                    # which sits after the last completed tool result.
                    increment_covered_by_breakpoint=leg > 0,
                    invalidation_offset=invalidation_offset,
                )
            )
            invalidation_offset = None
            previous_total = total
            segments.append(Segment(turn, "assistant_tool_call", profile.assistant_tool_call_tokens))
            segments.append(Segment(turn, "tool_result", profile.tool_result_tokens))

        request_index += 1
        total = profile.static_prefix_tokens + history_tokens()
        requests.append(
            Request(
                turn=turn,
                index=request_index,
                total_tokens=total,
                increment_tokens=max(0, total - previous_total),
                increment_covered_by_breakpoint=profile.tool_calls_per_turn > 0,
                invalidation_offset=invalidation_offset,
            )
        )
        previous_total = total
        segments.append(Segment(turn, "answer", profile.answer_tokens))

    return requests


def simulate(
    requests: list[Request],
    *,
    world: str,
    static_prefix_tokens: int,
    ttl_hit_rate: float = 1.0,
    prefix_already_cached: bool = False,
) -> list[Charge]:
    """Bucket each request's input tokens into cached / write / uncached.

    ``world`` is ``"pre"`` (arm A: reads pinned at the static prefix, the whole
    history re-written every request) or ``"post"`` (arm S: each byte written
    once, then read).

    ``ttl_hit_rate`` < 1 models the 5m history TTL expiring between turns: that
    fraction of history reads become misses and are re-written at the 5m rate
    instead. The static 1h prefix is not subject to it.

    Two different visibility lags, both taken from the measurement rather than
    assumed: the static 1h prefix written on request 1 is READ on request 2 in
    every measured arm, so it carries a one-request lag, while history
    breakpoints only ever hit from a write two or more requests back (A1
    observation 4).
    """
    charges: list[Charge] = []
    seals: list[tuple[int, int]] = []

    for position, request in enumerate(requests):
        if request.invalidation_offset is not None:
            seals = [(index, min(total, request.invalidation_offset)) for index, total in seals]

        uncached = 0 if request.increment_covered_by_breakpoint else request.increment_tokens

        charge = Charge()
        if position == 0 and not prefix_already_cached:
            charge.write_1h_tokens = static_prefix_tokens
            charge.uncached_tokens = min(uncached, request.total_tokens - static_prefix_tokens)
            charge.write_5m_tokens = request.total_tokens - static_prefix_tokens - charge.uncached_tokens
            seals.append((request.index, request.total_tokens - charge.uncached_tokens))
            charges.append(charge)
            continue

        if world == "pre":
            readable = static_prefix_tokens
        else:
            visible = [total for index, total in seals if index <= request.index - WRITE_VISIBILITY_LAG_REQUESTS]
            readable = max([static_prefix_tokens, *visible]) if visible else static_prefix_tokens

        readable = min(readable, request.total_tokens)
        history_read = max(0, readable - static_prefix_tokens)
        expired = int(round(history_read * (1.0 - ttl_hit_rate)))

        charge.cached_tokens = readable - expired
        charge.uncached_tokens = min(uncached, request.total_tokens - readable)
        charge.write_5m_tokens = request.total_tokens - charge.cached_tokens - charge.uncached_tokens
        charges.append(charge)
        seals.append((request.index, request.total_tokens - charge.uncached_tokens))

    return charges


def price(charges: list[Charge], requests: list[Request], model: str) -> WorldResult:
    """Price each request with the shipped billing function, grouped by turn."""
    result = WorldResult(charges=charges)
    per_turn: dict[int, float] = {}
    for request, charge in zip(requests, charges, strict=True):
        cost = compute_cost(
            model_name=model,
            input_tokens=charge.uncached_tokens,
            output_tokens=0,
            cached_tokens=charge.cached_tokens,
            cache_write_tokens=charge.write_5m_tokens,
            cache_write_ttl="5m",
        )["total_cost_usd"]
        if charge.write_1h_tokens:
            cost += compute_cost(
                model_name=model,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
                cache_write_tokens=charge.write_1h_tokens,
                cache_write_ttl="1h",
            )["total_cost_usd"]
        per_turn[request.turn] = per_turn.get(request.turn, 0.0) + cost
    result.per_turn_cost = [per_turn[turn] for turn in sorted(per_turn)]
    return result


def model_profile(profile: Profile, model: str, *, stamp_cost: int) -> dict[str, Any]:
    requests = build_requests(profile, stamp_cost=stamp_cost)
    pre = price(simulate(requests, world="pre", static_prefix_tokens=profile.static_prefix_tokens), requests, model)
    post = price(simulate(requests, world="post", static_prefix_tokens=profile.static_prefix_tokens), requests, model)
    post_half = price(
        simulate(
            requests,
            world="post",
            static_prefix_tokens=profile.static_prefix_tokens,
            ttl_hit_rate=0.5,
        ),
        requests,
        model,
    )
    saved = pre.total_cost - post.total_cost
    saved_half = pre.total_cost - post_half.total_cost
    return {
        "profile": profile.key,
        "label": profile.label,
        "model": model,
        "requests": len(requests),
        "requests_per_turn": profile.requests_per_turn,
        "final_request_tokens": requests[-1].total_tokens,
        "pre_cost_usd": pre.total_cost,
        "post_cost_usd": post.total_cost,
        "post_half_ttl_cost_usd": post_half.total_cost,
        "saved_usd": saved,
        "saved_pct": (saved / pre.total_cost * 100.0) if pre.total_cost else 0.0,
        "saved_half_ttl_usd": saved_half,
        "saved_half_ttl_pct": (saved_half / pre.total_cost * 100.0) if pre.total_cost else 0.0,
        "pre_totals": pre.totals(),
        "post_totals": post.totals(),
        "pre_per_turn": pre.per_turn_cost,
        "post_per_turn": post.per_turn_cost,
    }


# --------------------------------------------------------------------------
# Cross-check against the measured A1 run
# --------------------------------------------------------------------------


def _measured_arm(evidence: dict[str, Any], arm: str) -> list[dict[str, int]]:
    rows = []
    for entry in evidence["attribution_table"]:
        if entry["arm"] != arm:
            continue
        rows.append(
            {
                "read": entry["cache_read_input_tokens"],
                "write": entry["cache_creation_input_tokens"],
                "input": entry["input_tokens"],
                "total": (
                    entry["cache_read_input_tokens"] + entry["cache_creation_input_tokens"] + entry["input_tokens"]
                ),
            }
        )
    return rows


def cross_check(measured_arms_path: Path) -> dict[str, Any]:
    """Replay the measured A1 conversation through the model and compare.

    The model is fed ONLY the harness's measured request sizes (total billable
    input tokens per request) and the measured static prefix; it then predicts
    the read/write/uncached split and the dollar cost, which are compared with
    what Anthropic actually billed.

    The input is the checked-in fixture holding exactly those per-request
    counters for arms A and S. The full raw capture is not checked in: it is
    reproducible by re-running ``a1_history_cache_attribution.py``, and this
    model reads four integers per request out of it.
    """
    evidence = json.loads(measured_arms_path.read_text(encoding="utf-8"))
    model = evidence["run"]["model"]
    measured_a = _measured_arm(evidence, "A")
    measured_s = _measured_arm(evidence, "S")
    static_prefix = measured_a[0]["write"]

    def to_requests(rows: list[dict[str, int]]) -> list[Request]:
        requests: list[Request] = []
        previous = static_prefix
        for index, row in enumerate(rows, start=1):
            requests.append(
                Request(
                    turn=(index + 1) // 2,
                    index=index,
                    total_tokens=row["total"],
                    increment_tokens=max(0, row["total"] - previous),
                    # The A1 harness runs two legs per turn: an odd-indexed
                    # tool_call leg that opens the turn with a fresh user
                    # message (uncovered), then an even-indexed answer leg
                    # whose increment is the completed tool result (covered).
                    increment_covered_by_breakpoint=index % 2 == 0,
                )
            )
            previous = row["total"]
        return requests

    def measured_cost(rows: list[dict[str, int]]) -> float:
        total = 0.0
        for index, row in enumerate(rows):
            # Only the cold first request writes the static prefix, and the
            # harness recorded that write in the 1h ephemeral bucket.
            ttl = "1h" if index == 0 and rows[0]["read"] == 0 else "5m"
            total += compute_cost(
                model_name=model,
                input_tokens=row["input"],
                output_tokens=0,
                cached_tokens=row["read"],
                cache_write_tokens=row["write"],
                cache_write_ttl=ttl,
            )["total_cost_usd"]
        return total

    out: dict[str, Any] = {"model": model, "static_prefix_tokens": static_prefix, "arms": {}}
    for arm, rows, world in (("A", measured_a, "pre"), ("S", measured_s, "post")):
        requests = to_requests(rows)
        # Arm S ran immediately after arms A and B, so it started against an
        # already-warm static prefix (its first request READS 10,325 rather
        # than writing it). Feed the model the same starting condition.
        warm_start = rows[0]["read"] > 0
        charges = simulate(
            requests,
            world=world,
            static_prefix_tokens=static_prefix,
            prefix_already_cached=warm_start,
        )
        predicted = price(charges, requests, model)
        measured_total = measured_cost(rows)
        read_deltas = []
        for row, charge in zip(rows, charges, strict=True):
            if row["read"] == 0 and charge.cached_tokens == 0:
                read_deltas.append(0.0)
                continue
            base = max(row["read"], 1)
            read_deltas.append(abs(charge.cached_tokens - row["read"]) / base * 100.0)
        out["arms"][arm] = {
            "world": world,
            "requests": len(rows),
            "measured_cost_usd": measured_total,
            "modelled_cost_usd": predicted.total_cost,
            "cost_delta_pct": (predicted.total_cost - measured_total) / measured_total * 100.0,
            "max_read_delta_pct": max(read_deltas),
            "mean_read_delta_pct": sum(read_deltas) / len(read_deltas),
            "measured_reads": [row["read"] for row in rows],
            "modelled_reads": [charge.cached_tokens for charge in charges],
            "measured_writes": [row["write"] for row in rows],
            "modelled_writes": [charge.write_5m_tokens + charge.write_1h_tokens for charge in charges],
        }
    return out


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def rate_rows() -> list[tuple[str, dict[str, float | None]]]:
    rows = []
    for model in MODELS:
        spec = get_model_spec(model)
        if spec is None or spec.cost_per_1k_tokens is None:
            raise KeyError(f"registry has no rates for {model!r}")
        rows.append((model, spec.cost_per_1k_tokens))
    return rows


def _usd(value: float) -> str:
    return f"${value:,.4f}"


def render_report(results: list[dict[str, Any]], checks: dict[str, Any], stamp_costs: dict[str, int]) -> str:
    lines: list[str] = []
    add = lines.append

    add(f"# Prompt-cache savings model ({DOC_DATE})")
    add("")
    add(
        "Converts experiment A1's measured cache mechanism into dollars. Every rate below is read from the "
        "model registry (`get_model_spec`) and applied through the shipped billing function "
        "`framework.billing.pricing.compute_cost`. Generated by "
        "`scripts/experiments/cache_savings_model.py`."
    )
    add("")

    add("## Rates used (source: `framework/llm/model_registry.py`, per 1k tokens)")
    add("")
    add("| model | input | cached read | cache write (5m) | cache write (1h) |")
    add("| --- | ---: | ---: | ---: | ---: |")
    for model, rates in rate_rows():
        input_rate = float(rates["input"] or 0.0)
        add(
            f"| `{model}` | ${input_rate:.5f} | ${float(rates['cached'] or 0.0):.5f} | "
            f"${float(rates['cache_write'] or 0.0):.5f} | ${input_rate * 2:.5f} |"
        )
    add("")
    add(
        "The 1h column is not a registry field: `compute_cost` prices an Anthropic 1h cache write at "
        "`input_rate * 2` (`framework/billing/pricing.py`, `_ANTHROPIC_CACHE_WRITE_PROVIDERS` branch). "
        "The registry `cache_write` rate is the 5m rate and is exactly 1.25x input for both models; "
        "`cached` is exactly 0.1x input for both."
    )
    add("")

    add("## Assumptions")
    add("")
    add(f"- {TURNS} user turns per conversation; input cost only (output tokens are identical in both worlds).")
    add(
        f"- Static tools+system prefix: {STATIC_PREFIX_TOKENS:,} tokens, "
        "written once at the historical experiment's `1h` TTL "
        "(current system/tools default is `5m`). A1 measured the real prefix at 10,325 tokens for a "
        "45,918-char system prompt plus 3 tool schemas."
    )
    add(
        "- History breakpoints use the experiment's `5m` TTL (`_DEFAULT_HISTORY_ANTHROPIC_CACHE_TTL`), priced at the "
        "registry `cache_write` rate."
    )
    add(
        f"- Write-visibility lag of {WRITE_VISIBILITY_LAG_REQUESTS} requests, from A1 observation 4: every observed "
        "hit came from a write made at least two requests earlier."
    )
    for model, cost in stamp_costs.items():
        add(
            f"- `<sent_at/>` stamp measured at {cost} tokens per user turn on `{model}` (rendered by the real "
            f"`stamp_user_message`); charged in both worlds."
        )
    add("- A tool-calling turn is one provider request per tool call plus one answer request.")
    add(
        "- Per-turn token shapes (not measured, stated so they can be challenged): user 150 tokens, assistant "
        "tool-call turn 100 tokens, final answer 150/250/400 tokens for light/agentic/heavy."
    )
    add(
        f"- Eviction (heavy research only): `HYDRATION_TTL_USER_TURNS={HYDRATION_TTL_USER_TURNS}`, "
        f"`EVICTION_SIZE_THRESHOLD={EVICTION_SIZE_THRESHOLD:,}` CHARACTERS "
        "(`framework/agents/hydration_retention.py`). A 5k-token JSON result is roughly "
        f"{5_000 * CHARS_PER_TOKEN:,} chars, well over the threshold, so it is stubbed "
        f"(~{EVICTION_STUB_TOKENS} tokens) once three user turns have passed. Eviction rewrites history IN PLACE, "
        "so the model invalidates every cached byte after the rewrite point -- prompt caching is strictly "
        "prefix-ordered."
    )
    add(
        "- The agentic profile's 2k-token results also exceed the 5,000-CHARACTER eviction threshold; eviction is "
        "modelled off there because it only fires for tools that opt in with `evictable=True`. Turning it on "
        "would move that profile toward the heavy profile's numbers."
    )
    add("")

    add("## Cost per conversation (25 turns, input tokens only)")
    add("")
    add(
        "| profile | model | requests | final req tokens | PRE $ | POST $ | saved $ | saved % | "
        "POST @50% TTL hit $ | saved % @50% |"
    )
    add("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in results:
        add(
            f"| {row['profile']} | `{row['model'].split('/')[-1]}` | {row['requests']} | "
            f"{row['final_request_tokens']:,} | {_usd(row['pre_cost_usd'])} | {_usd(row['post_cost_usd'])} | "
            f"{_usd(row['saved_usd'])} | {row['saved_pct']:.1f}% | {_usd(row['post_half_ttl_cost_usd'])} | "
            f"{row['saved_half_ttl_pct']:.1f}% |"
        )
    add("")
    add(
        "The 50%-TTL-hit column is the sensitivity row: the history cache lives 5 minutes, so a conversation "
        "whose turns are further apart than that loses the read on the expired portion and re-writes it. At a "
        "50% hit rate half of every request's history read is re-billed at the 5m write rate instead of the "
        "cached rate. The static 1h prefix is unaffected."
    )
    add("")

    add("## Token trajectory (what moves the money)")
    add("")
    add("| profile | model | PRE cached | PRE 5m-write | PRE uncached | POST cached | POST 5m-write | POST uncached |")
    add("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in results:
        pre_t, post_t = row["pre_totals"], row["post_totals"]
        add(
            f"| {row['profile']} | `{row['model'].split('/')[-1]}` | {pre_t['cached_tokens']:,} | "
            f"{pre_t['write_5m_tokens']:,} | {pre_t['uncached_tokens']:,} | {post_t['cached_tokens']:,} | "
            f"{post_t['write_5m_tokens']:,} | {post_t['uncached_tokens']:,} |"
        )
    add("")

    add("## Per-turn cost curve (sonnet, USD per turn)")
    add("")
    add("| turn | " + " | ".join(f"{row['profile']} PRE / POST" for row in results if "sonnet" in row["model"]) + " |")
    sonnet_rows = [row for row in results if "sonnet" in row["model"]]
    add("| ---: | " + " | ".join(["---:"] * len(sonnet_rows)) + " |")
    for turn in range(TURNS):
        cells = [f"{_usd(row['pre_per_turn'][turn])} / {_usd(row['post_per_turn'][turn])}" for row in sonnet_rows]
        add(f"| {turn + 1} | " + " | ".join(cells) + " |")
    add("")

    add("## Cross-check against the measured A1 run")
    add("")
    add(
        f"Model replayed over the measured request sizes from "
        f"`scripts/experiments/fixtures/a1-measured-arms-{DOC_DATE}.json` "
        f"(`{checks['model']}`, static prefix {checks['static_prefix_tokens']:,} tokens). The model is given only "
        "each request's total billable input tokens; it predicts the read/write/uncached split and the cost."
    )
    add("")
    add("| arm | world | requests | measured $ | modelled $ | cost delta | mean read delta | max read delta |")
    add("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for arm, data in checks["arms"].items():
        add(
            f"| {arm} | {data['world'].upper()}-FIX | {data['requests']} | {_usd(data['measured_cost_usd'])} | "
            f"{_usd(data['modelled_cost_usd'])} | {data['cost_delta_pct']:+.1f}% | "
            f"{data['mean_read_delta_pct']:.1f}% | {data['max_read_delta_pct']:.1f}% |"
        )
    add("")
    add(
        "Arm A is the PRE-FIX world (trailing per-request datetime block); arm S is the POST-FIX shipped shape "
        "(no trailing runtime message, `<sent_at/>` stamps on user turns)."
    )
    add("")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--measured-arms", default=str(A1_MEASURED_ARMS))
    args = parser.parse_args()

    stamp_costs = {model: stamp_tokens(model) for model in MODELS}
    results = [model_profile(profile, model, stamp_cost=stamp_costs[model]) for profile in PROFILES for model in MODELS]
    checks = cross_check(Path(args.measured_arms))
    report = render_report(results, checks, stamp_costs)

    out_path = Path(args.out)
    if out_path.name != "-":
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report, encoding="utf-8")
    print(report)
    if out_path.name != "-":
        print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
