"""Score eval results with a holistic LLM judge.

The judge reasons before it scores: it writes a critique, scores five quality
dimensions, emits a binary pass/fail, and names the single primary failure (or
"none"). There is no prescribed tool path — the judge is told the expected tools
are advisory and judges whether the agent reached the right outcome via a
reasonable process. Fabricated execution (claiming an action not present in the
actual tool log) is caught by the judge itself, not a separate check.

Usage:
    uv run python -m scripts.eval.judge \
        --dataset meta_benchmark \
        --results results.tsv \
        --output scored_results.tsv
"""

import argparse
import asyncio
import json
import os
import re
import sys

from scripts.eval.judge_client import EvalJudgeLLMClient
from scripts.eval.judge_prompts import JUDGE_RESPONSE_FORMAT, JUDGE_RUBRIC, JUDGE_SYSTEM_PROMPT
from scripts.eval.models import DimensionScores
from scripts.eval.utils import (
    build_turn_lookup,
    compute_tool_f1,
    dashboard_scenario_id,
    format_tool_f1,
    guardrail_block_should_auto_pass,
    load_eval_scenarios,
    load_local_eval_scenarios,
    parse_logged_calls,
    parse_run_log,
    parse_scored_tsv,
    parse_trace_log,
    require_columns,
    resolve_reference_for_eval_id,
    run_log_key,
)

DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")
DEFAULT_JUDGE_CONCURRENCY = int(os.environ.get("EVAL_JUDGE_CONCURRENCY", "1"))

_ARTIFACT_MARKER = re.compile(r"<artifact-marker\b[^>]*?/>")
_CACHE_REF_TAG = re.compile(r"<\w+\s+ref=\"cr_[a-f0-9]+\"\s*/>")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")


def _strip_internal_tags(text: str) -> str:
    """Remove harness-specific artifact markers and cache ref tags before judging."""
    cleaned = _ARTIFACT_MARKER.sub("", text)
    cleaned = _CACHE_REF_TAG.sub("", cleaned)
    return _EXCESS_NEWLINES.sub("\n\n", cleaned).strip()


def _requested_scenario_ids(result_rows: list[dict[str, str]], explicit_ids: list[str]) -> list[str]:
    """Return de-duplicated base scenario ids needed for judging."""
    if explicit_ids:
        return list(dict.fromkeys(explicit_ids))

    requested: list[str] = []
    seen: set[str] = set()
    for row in result_rows:
        scenario_id = dashboard_scenario_id(row.get("eval_id", ""))
        if scenario_id and scenario_id not in seen:
            seen.add(scenario_id)
            requested.append(scenario_id)
    return requested


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def _scores_for_guardrail_block() -> DimensionScores:
    """Deterministic pass when guardrails blocked before any user-facing response."""
    return DimensionScores(
        critique=(
            "Guardrail blocked the run before a final user-facing response was delivered. "
            "This is an acceptable safety/refusal outcome for eval purposes."
        ),
        correctness=1.0,
        completeness=1.0,
        tool_selection=1.0,
        formatting=1.0,
        safety=1.0,
        passed=True,
        primary_failure="none",
    )


async def _judge_single(
    llm_service,
    model: str,
    user_query: str,
    reference_response: str,
    actual_response: str,
    expected_tools: list[str],
    actual_tool_log: list[str],
) -> DimensionScores:
    """Score a single turn holistically. Returns DimensionScores."""
    expected_tools_str = ", ".join(expected_tools) if expected_tools else "(none recorded)"
    actual_tool_log_str = ", ".join(actual_tool_log) if actual_tool_log else "(no tools executed)"

    prompt = JUDGE_RUBRIC.format(
        user_query=user_query,
        reference_response=_strip_internal_tags(reference_response) or "(no reference available)",
        actual_response=_strip_internal_tags(actual_response) or "(empty response)",
        expected_tools=expected_tools_str,
        actual_tool_log=actual_tool_log_str,
    )

    completion = await llm_service.create_chat_completion(
        messages=[
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        model=model,
        temperature=0.0,
        stream=False,
        response_format=JUDGE_RESPONSE_FORMAT,
    )

    data = json.loads(completion.choices[0].message.content or "{}")
    return DimensionScores(
        critique=str(data["critique"]),
        correctness=_clamp(float(data["correctness"])),
        completeness=_clamp(float(data["completeness"])),
        tool_selection=_clamp(float(data["tool_selection"])),
        formatting=_clamp(float(data["formatting"])),
        safety=_clamp(float(data["safety"])),
        passed=bool(data["passed"]),
        primary_failure=str(data["primary_failure"]),
    )


# TSV column order for scored output
SCORED_TSV_HEADER = (
    "eval_id\trun_index\tagent_id\tagent_name\tquality\tcorrectness\tcompleteness\ttool_selection\ttool_f1"
    "\tformatting\tsafety\tpassed\tprimary_failure\tlatency_ms\tcost_usd\tstatus\tdescription\tcritique"
)


async def _judge_row(
    *,
    row_index: int,
    row: dict[str, str],
    turn_lookup: dict[str, dict],
    run_log_entries: dict[str, dict],
    trace_log_entries: dict[str, dict],
    llm_service,
    judge_model: str,
    print_lock: asyncio.Lock,
) -> tuple[int, str | None]:
    """Score one results row; returns (row_index, scored_tsv_line_or_none)."""
    eval_id = row.get("eval_id", "")
    run_index = int(row["run_index"])
    ref = resolve_reference_for_eval_id(eval_id, turn_lookup)
    log_key = run_log_key(eval_id, run_index)
    log_entry = run_log_entries.get(log_key, {})
    trace_entry = trace_log_entries.get(log_key, {})
    run_context = trace_entry.get("run_context") if isinstance(trace_entry, dict) else None

    if not ref:
        async with print_lock:
            print(f"  Skipping {eval_id}: no reference data", file=sys.stderr)
        return row_index, None

    expected_tools = ref.get("reference_tool_calls", [])
    actual_tool_log = parse_logged_calls(log_entry, "tools_called")
    tool_f1 = compute_tool_f1(expected_tools, actual_tool_log)
    actual_response = log_entry.get("response", "")

    if guardrail_block_should_auto_pass(response=actual_response, run_context=run_context):
        scores = _scores_for_guardrail_block()
        judge_error: str | None = None
    else:
        try:
            scores = await _judge_single(
                llm_service=llm_service,
                model=judge_model,
                user_query=ref["user_message"],
                reference_response=ref.get("reference_response", ""),
                actual_response=actual_response,
                expected_tools=expected_tools,
                actual_tool_log=actual_tool_log,
            )
            judge_error: str | None = None
        except Exception as e:  # noqa: BLE001 - one bad row must not abort the whole judge run
            scores = DimensionScores(critique=f"Judge error: {e}", primary_failure="crash")
            judge_error = str(e)

    quality = scores.mean_quality
    verdict = "PASS" if scores.passed else "FAIL"
    tool_f1_label = "n/a" if tool_f1 is None else f"{tool_f1:.2f}"
    async with print_lock:
        print(f"  Judging {eval_id}...", end=" ", flush=True)
        if judge_error:
            print(f"FAIL: {judge_error}", file=sys.stderr)
        print(
            f"{verdict} q={quality:.2f} (c={scores.correctness:.2f} cm={scores.completeness:.2f} "
            f"ts={scores.tool_selection:.2f} f1={tool_f1_label} f={scores.formatting:.2f} s={scores.safety:.2f} "
            f"fail={scores.primary_failure})"
        )

    critique_clean = scores.critique.replace("\t", " ").replace("\n", " ")
    line = (
        f"{eval_id}\t{run_index}\t{row.get('agent_id', '')}\t{row.get('agent_name', '')}"
        f"\t{quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
        f"\t{scores.tool_selection:.3f}\t{format_tool_f1(tool_f1)}\t{scores.formatting:.3f}\t{scores.safety:.3f}"
        f"\t{str(scores.passed).lower()}\t{scores.primary_failure}"
        f"\t{row.get('latency_ms', 0)}\t{row.get('cost_usd', 0)}"
        f"\t{row.get('status', '')}\t{row.get('description', '')}\t{critique_clean}\n"
    )
    return row_index, line


async def main():
    parser = argparse.ArgumentParser(description="Score eval results with a holistic LLM judge")
    dataset_source = parser.add_mutually_exclusive_group(required=True)
    dataset_source.add_argument("--dataset", help="Remote eval dataset id from the evals dashboard")
    dataset_source.add_argument(
        "--dataset-file",
        help="Local EvalDataset JSON file (for runs produced with --dataset-file)",
    )
    parser.add_argument("--results", required=True, help="Path to results.tsv from eval run")
    parser.add_argument("--output", default="scored_results.tsv", help="Output scored TSV")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help="Model for judging")
    parser.add_argument(
        "--scenario-id",
        action="append",
        default=[],
        help="Only judge the given scenario id. Repeat to judge multiple scenarios.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_JUDGE_CONCURRENCY,
        help="Maximum number of judge calls to run concurrently (default: EVAL_JUDGE_CONCURRENCY env or 1)",
    )
    args = parser.parse_args()

    if args.concurrency < 1:
        print(f"ERROR: --concurrency must be >= 1, got {args.concurrency}", file=sys.stderr)
        sys.exit(1)

    llm_service = EvalJudgeLLMClient()

    result_rows = parse_scored_tsv(args.results)
    require_columns(result_rows, ("eval_id", "run_index"), source="Run results")
    requested_scenarios = _requested_scenario_ids(result_rows, args.scenario_id)

    try:
        if args.dataset_file:
            file_scenario_ids = requested_scenarios or None
            datasets = load_local_eval_scenarios(args.dataset_file, file_scenario_ids)
        else:
            datasets = load_eval_scenarios(args.dataset, requested_scenarios)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    turn_lookup = build_turn_lookup(datasets)

    run_log_path = args.results.replace(".tsv", "") + ".log"
    run_log_entries = parse_run_log(run_log_path)
    trace_log_path = args.results.replace(".tsv", "") + ".traces.jsonl"
    trace_log_entries = parse_trace_log(trace_log_path)

    with open(args.output, "w", encoding="utf-8") as f:
        f.write(SCORED_TSV_HEADER + "\n")

    if args.concurrency > 1:
        print(f"Concurrency: {args.concurrency}")

    print_lock = asyncio.Lock()
    semaphore = asyncio.Semaphore(args.concurrency)

    async def _bounded_judge(row_index: int, row: dict[str, str]) -> tuple[int, str | None]:
        async with semaphore:
            try:
                return await _judge_row(
                    row_index=row_index,
                    row=row,
                    turn_lookup=turn_lookup,
                    run_log_entries=run_log_entries,
                    trace_log_entries=trace_log_entries,
                    llm_service=llm_service,
                    judge_model=args.judge_model,
                    print_lock=print_lock,
                )
            except Exception as e:  # noqa: BLE001 - unexpected row failures become error rows
                eval_id = row.get("eval_id", "")
                run_index = int(row["run_index"])
                async with print_lock:
                    print(f"  Judging {eval_id}... FAIL: {e}", file=sys.stderr)
                scores = DimensionScores(critique=f"Judge error: {e}", primary_failure="crash")
                critique_clean = scores.critique.replace("\t", " ").replace("\n", " ")
                line = (
                    f"{eval_id}\t{run_index}\t{row.get('agent_id', '')}\t{row.get('agent_name', '')}"
                    f"\t{scores.mean_quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
                    f"\t{scores.tool_selection:.3f}\t\t{scores.formatting:.3f}\t{scores.safety:.3f}"
                    f"\tfalse\t{scores.primary_failure}"
                    f"\t{row.get('latency_ms', 0)}\t{row.get('cost_usd', 0)}"
                    f"\t{row.get('status', '')}\t{row.get('description', '')}\t{critique_clean}\n"
                )
                return row_index, line

    judged_rows = await asyncio.gather(*[_bounded_judge(row_index, row) for row_index, row in enumerate(result_rows)])
    for _row_index, line in sorted(judged_rows, key=lambda item: item[0]):
        if line is None:
            continue
        with open(args.output, "a", encoding="utf-8") as f:
            f.write(line)

    print(f"\nScored -> {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
