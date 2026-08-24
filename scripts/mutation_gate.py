#!/usr/bin/env python3
"""Mutation gate: prove the suite still catches the bugs it claims to cover.

``.cursor/rules/05-testing-and-ops.mdc`` requires breaking a behaviour on
purpose and watching the test fail. It also notes that this stays authoring
evidence "unless an automated mutation gate exists". This is that gate.

Each entry in ``MUTATIONS`` is a bug this codebase could plausibly ship. The
gate applies one at a time, runs the suite, and reports which ones the suite
failed to notice. A surviving mutation is either a missing test or unreachable
code — check which before writing the test.

Usage:
    uv run python scripts/mutation_gate.py                 # run every mutation
    uv run python scripts/mutation_gate.py --id M4 M8      # run a subset
    uv run python scripts/mutation_gate.py --list          # show the catalog

Exit code is the number of *unaccounted* survivors, so CI can gate on it.
An entry that no longer applies is reported as a survivor, because a stale
catalog entry is measuring nothing.

Adding a mutation: pick a behaviour whose loss would hurt in production, write
the smallest source edit that removes it, and describe the production impact in
``impact`` — that text is what a future reader uses to judge whether a survivor
matters. Mutate the *contract*, not the syntax.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Tests that are known-flaky under full-suite ordering and would mask results.
_DESELECT = (
    "tests/unit/framework/test_extensions.py::"
    "test_extension_platform_model_policy_replaces_platform_ids_without_removing_byo_support"
)

_SUITE_PREFIX = (
    "uv",
    "run",
    "python",
    "-m",
    "pytest",
    "-q",
    "--no-cov",
    "-x",
    "-p",
    "scripts.ci_test_sharding",
    "-p",
    "no:randomly",
    "--deselect",
    _DESELECT,
)


@dataclass(frozen=True)
class Mutation:
    id: str
    path: str
    old: str
    new: str
    impact: str
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M1-connection-reuse",
        "framework/llm/http_client.py",
        "keepalive_expiry=_DEFAULT_KEEPALIVE_EXPIRY,",
        "keepalive_expiry=0.0,",
        "Connection reuse disabled: every LLM call pays a fresh TCP+TLS handshake.",
        ("tests/unit/framework/test_http_client.py",),
    ),
    Mutation(
        "M2-reasoning-effort",
        "framework/llm/model_registry.py",
        'DEFAULT_REASONING_EFFORT = "low"',
        'DEFAULT_REASONING_EFFORT = "high"',
        "Every turn jumps to high reasoning: large TTFT and cost regression.",
        ("tests/unit/framework/test_model_registry.py",),
    ),
    Mutation(
        "M3-prompt-cache-off",
        "framework/llm/_prompt_cache.py",
        '"cache_control": _cache_control_marker(default_ttl, env_var=ttl_env_var),',
        '"cache_control": None,',
        "Anthropic prompt caching disabled: full prefill on every call.",
        ("tests/component/llm/test_anthropic_cache_ttl.py",),
    ),
    Mutation(
        "M4-ttft-overwrite",
        "framework/agents/agent.py",
        'if "first_llm_first_chunk_seconds" not in context.custom_metrics:',
        "if True:",
        "TTFT overwritten by each model turn, so a multi-turn run reports its last hop's latency as the user's wait.",
        ("tests/unit/framework/test_agent_final_metrics_nonblocking.py",),
    ),
    Mutation(
        "M5-latency-stage-collision",
        "framework/agents/agent.py",
        'stages[f"{prefix}.{name}"] = duration_ms',
        "stages[name] = duration_ms",
        "Stage names lose their prefix, so chat_preparation.total and "
        "outbox.enqueue.total silently overwrite each other.",
        ("tests/unit/framework/test_agent_final_metrics_nonblocking.py",),
    ),
    Mutation(
        "M6-metrics-always-success",
        "framework/models/executable.py",
        "finalize_metrics(\n                            success=success,",
        "finalize_metrics(\n                            success=True,",
        "Every run records success=True: failures vanish from metrics and alerting.",
        ("tests/unit/framework/test_execution_metrics_single_row.py",),
    ),
    Mutation(
        "M7-drop-request-stamp",
        "app/endpoints/execution.py",
        "request_started_at=(\n"
        "            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None\n"
        "        ),",
        "request_started_at=None,",
        "End-to-end TTFT silently stops being recorded for every chat request.",
        ("tests/unit/endpoints/test_chat_ttft_plumbing.py",),
    ),
    Mutation(
        "M8-http2-off",
        "framework/llm/http_client.py",
        "def _http2_available() -> bool:",
        "def _http2_available() -> bool:\n    return False",
        "HTTP/2 multiplexing silently off for every provider call.",
        ("tests/unit/framework/test_http_client.py",),
    ),
    Mutation(
        "M9-false-compaction-progress",
        "framework/agents/tool_executor.py",
        "if background_compaction_scheduled:",
        "if background_compaction_scheduled or proactive_compaction:",
        "A deduplicated or already-current compaction reports background work that was never scheduled.",
        ("tests/unit/framework/test_history_compaction_trigger.py",),
    ),
    Mutation(
        "M10-unknown-window-uncapped",
        "framework/agents/conversation_memory.py",
        "window = UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS",
        "window = 10**9",
        "An unregistered model bypasses the conservative tail cap and can send an unbounded history to its provider.",
        ("tests/unit/framework/test_history_token_ceiling.py",),
    ),
    Mutation(
        "M11-history-delete-invalidation",
        "framework/services/conversation_service.py",
        "await result_cache.clear_conversation(conversation_id)\n"
        "        await invalidate_history_caches(conversation_id)",
        "await result_cache.clear_conversation(conversation_id)",
        "Deleted conversations retain root and sub-agent history snapshots in Redis and worker-local caches.",
        (
            "tests/unit/framework/test_conversation_service.py",
            "tests/unit/framework/test_history_cache_migration.py",
        ),
    ),
    Mutation(
        "M12-sub-agent-history-delete-invalidation",
        "framework/agents/history_rebuilder.py",
        'await _sub_agent_history_cache.delete_prefix(f"{tenant_id}:{conversation_id}:sub-agent:")',
        "return",
        "Deleted conversations retain scoped sub-agent history snapshots in Redis and worker-local caches.",
        ("tests/unit/framework/test_history_cache_migration.py",),
    ),
    Mutation(
        "M13-cached-summary-eviction",
        "framework/agents/hydration_retention.py",
        "if isinstance(message.get(CACHED_TOOL_RESULT_KEY), dict) and message[CACHED_TOOL_RESULT_KEY]:\n"
        "            continue",
        "if False:\n            continue",
        "Cached-tool summaries lose their durable cache reference after the next user turn.",
        (
            "tests/unit/framework/test_hydration_retention_build_stub.py",
            "tests/unit/framework/test_history_cache_migration.py",
        ),
    ),
    Mutation(
        "M14-artifact-ids-eviction",
        "framework/agents/hydration_retention.py",
        'history[idx] = {**message, "content": _build_stub(tool_name, call_id, artifact_ids=artifact_ids)}',
        'history[idx] = {**message, "content": _build_stub(tool_name, call_id)}',
        "Eviction stubs silently drop server-validated artifact references from tool results.",
        ("tests/unit/framework/test_hydration_retention_build_stub.py",),
    ),
    Mutation(
        "M15-history-cache-tenant-fail-open",
        "framework/agents/history_rebuilder.py",
        '        return None\n    return f"{tenant_id}:{conversation_id}"',
        '        return f":{conversation_id}"\n    return f"{tenant_id}:{conversation_id}"',
        "History snapshots without a tenant use a shared empty namespace and can leak across tenants.",
        ("tests/unit/framework/test_history_cache_migration.py::test_rebuild_without_tenant_skips_root_history_cache",),
    ),
    Mutation(
        "M16-sub-agent-cache-tenant-fail-open",
        "framework/agents/history_rebuilder.py",
        (
            "        return None\n"
            '    return f"{tenant_id}:{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"'
        ),
        '        return f":{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"\n'
        '    return f"{tenant_id}:{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"',
        "Sub-agent snapshots without a tenant use a shared empty namespace and can leak across tenants.",
        ("tests/unit/framework/test_history_cache_migration.py::test_sub_agent_history_without_tenant_skips_cache",),
    ),
    Mutation(
        "M17-replay-decay-counter",
        "framework/agents/history_rebuilder.py",
        "            f'<replay_enrichment_omitted reason=\"stale_history\" '\n"
        "            f'ttl_user_turns=\"{_history_replay_enrichment_ttl_user_turns()}\">'",
        "            f'<replay_enrichment_omitted reason=\"stale_history\" '\n"
        "            f'user_turns_after=\"0\" '\n"
        "            f'ttl_user_turns=\"{_history_replay_enrichment_ttl_user_turns()}\">'",
        "A changing age counter makes every already-decayed history prefix look newly changed on rebuild.",
        (
            "tests/unit/framework/test_history_cache_migration.py::"
            "test_warm_delta_ages_old_enrichment_once_with_stable_structural_version",
        ),
    ),
)


class SuiteOutcome(Enum):
    GREEN = "green"
    CAUGHT = "caught"
    INVALID = "invalid"


def _run_suite(tests: tuple[str, ...]) -> tuple[SuiteOutcome, str]:
    proc = subprocess.run(
        (*_SUITE_PREFIX, *tests),
        cwd=PROJECT_ROOT,
        env={**os.environ, "CI_FAIL_ON_SKIP": os.environ.get("CI_FAIL_ON_SKIP", "1"), "CI_TEST_SHARD": "all"},
        capture_output=True,
        text=True,
        timeout=3600,
    )
    output = f"{proc.stdout}\n{proc.stderr}"
    tallies = [line for line in output.splitlines() if any(word in line for word in ("passed", "failed", "skipped"))]
    summary = tallies[-1] if tallies else "no pytest summary line"
    if proc.returncode == 1 and re.search(r"\b\d+ failed\b", summary):
        tail = "\n".join(output.splitlines()[-12:])
        return SuiteOutcome.CAUGHT, f"{summary}\n{tail}"
    if proc.returncode != 0:
        tail = "\n".join(output.splitlines()[-12:])
        return SuiteOutcome.INVALID, f"invalid test run ({summary})\n{tail}"
    # Pytest exits zero when collection produces only skips. Treat that as a
    # failed gate: a mutation must be observed by executed tests, not by an
    # empty or environment-skipped selection.
    if not re.search(r"\b\d+ passed\b", summary):
        return SuiteOutcome.INVALID, f"no passing tests ({summary})"
    return SuiteOutcome.GREEN, summary


def _baseline(mutations: list[Mutation]) -> None:
    """A suite that is already red makes every mutation look 'caught'."""
    tests = tuple(dict.fromkeys(test for mutation in mutations for test in mutation.tests))
    outcome, summary = _run_suite(tests)
    if outcome is not SuiteOutcome.GREEN:
        print(f"ABORT: suite is red before any mutation — fix that first.\n  {summary}")
        sys.exit(255)
    print(f"baseline green | {summary}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--id", nargs="+", help="Only run these mutation ids")
    parser.add_argument("--list", action="store_true", help="Print the catalog and exit")
    args = parser.parse_args()

    selected = [m for m in MUTATIONS if not args.id or m.id in set(args.id)]

    if args.list:
        for mutation in selected:
            print(f"{mutation.id:28} {mutation.path}\n    {mutation.impact}")
        return

    if not selected:
        print("No mutations matched.")
        sys.exit(2)

    _baseline(selected)

    survivors: list[Mutation] = []
    for mutation in selected:
        path = PROJECT_ROOT / mutation.path
        original = path.read_bytes()
        old = mutation.old.encode()
        if old not in original:
            print(f"{mutation.id}: STALE — target text not found in {mutation.path}; update the catalog")
            survivors.append(mutation)
            continue

        backup = path.with_suffix(path.suffix + ".mutbak")
        shutil.copy2(path, backup)
        try:
            path.write_bytes(original.replace(old, mutation.new.encode(), 1))
            outcome, summary = _run_suite(mutation.tests)
            if outcome is not SuiteOutcome.CAUGHT:
                survivors.append(mutation)
            print(f"{mutation.id}: {outcome.value.upper()} | {summary}", flush=True)
        finally:
            shutil.move(str(backup), str(path))
            # A mutation left behind would poison every later run.
            assert path.read_bytes() == original, f"restore failed for {mutation.path}"

    print(f"\ncaught {len(selected) - len(survivors)}/{len(selected)}")
    for mutation in survivors:
        print(f"  SURVIVED {mutation.id}: {mutation.impact}")
    sys.exit(len(survivors))


if __name__ == "__main__":
    main()
