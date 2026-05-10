"""Score eval results using a multi-dimensional LLM judge + programmatic tool accuracy.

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
from scripts.eval.models import DimensionScores, EvalDataset
from scripts.eval.utils import load_eval_scenarios, parse_run_log, parse_scored_tsv

DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")

_ARTIFACT_MARKER = re.compile(r"<artifact-marker\b[^>]*?/>")
_CACHE_REF_TAG = re.compile(r"<\w+\s+ref=\"cr_[a-f0-9]+\"\s*/>")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")
_AGENT_CALL_RE = re.compile(r"[A-Za-z0-9_]*Agent$")


def _strip_internal_tags(text: str) -> str:
    """Remove harness-specific artifact markers and cache ref tags before judging."""
    cleaned = _ARTIFACT_MARKER.sub("", text)
    cleaned = _CACHE_REF_TAG.sub("", cleaned)
    return _EXCESS_NEWLINES.sub("\n\n", cleaned).strip()


def _compute_tool_f1(reference: list[str], actual: list[str]) -> float:
    """Compute F1 score for tool call accuracy.

    Compares sets of tool names (order-independent).
    Returns 1.0 if both are empty (no tools expected, none called).
    """
    ref_set = set(reference)
    act_set = set(actual)

    if not ref_set and not act_set:
        return 1.0
    if not ref_set or not act_set:
        return 0.0

    true_positives = len(ref_set & act_set)
    precision = true_positives / len(act_set) if act_set else 0.0
    recall = true_positives / len(ref_set) if ref_set else 0.0

    if precision + recall == 0:
        return 0.0
    return 2 * (precision * recall) / (precision + recall)


def _parse_logged_calls(log_entry: dict[str, str], key: str) -> list[str]:
    raw = log_entry.get(key, "none")
    return [item.strip() for item in raw.split(",") if item.strip() and item.strip() != "none"]


def _split_reference_calls(
    reference_tool_calls: list[str],
    reference_sub_agent_calls: list[str],
    reference_direct_tool_calls: list[str],
) -> tuple[list[str], list[str]]:
    if reference_sub_agent_calls or reference_direct_tool_calls:
        return list(reference_sub_agent_calls), list(reference_direct_tool_calls)

    inferred_sub_agents: list[str] = []
    inferred_direct_tools: list[str] = []
    for name in reference_tool_calls:
        if _AGENT_CALL_RE.fullmatch(name):
            inferred_sub_agents.append(name)
        else:
            inferred_direct_tools.append(name)
    return inferred_sub_agents, inferred_direct_tools


def _build_turn_lookup(datasets: list[EvalDataset]) -> dict[str, dict]:
    lookup: dict[str, dict] = {}
    for ds in datasets:
        for i, turn in enumerate(ds.turns):
            key = f"{ds.id}_t{i}"
            lookup[key] = {
                "user_message": turn.user_message,
                "reference_response": turn.reference_response,
                "reference_tool_calls": turn.reference_tool_calls,
                "reference_sub_agent_calls": turn.reference_sub_agent_calls,
                "reference_direct_tool_calls": turn.reference_direct_tool_calls,
                "reference_task_calls": turn.reference_task_calls,
            }
    return lookup


def _base_scenario_id(eval_id: str) -> str:
    """Strip turn indices and replay suffixes from a scored eval id."""
    scenario = eval_id.rsplit("_t", 1)[0] if "_t" in eval_id else eval_id
    return scenario.split("__", 1)[0] if "__" in scenario else scenario


def _requested_scenario_ids(result_rows: list[dict[str, str]], explicit_ids: list[str]) -> list[str]:
    """Return de-duplicated base scenario ids needed for judging."""
    if explicit_ids:
        return list(dict.fromkeys(explicit_ids))

    requested: list[str] = []
    seen: set[str] = set()
    for row in result_rows:
        scenario_id = _base_scenario_id(row.get("eval_id", ""))
        if scenario_id and scenario_id not in seen:
            seen.add(scenario_id)
            requested.append(scenario_id)
    return requested


def _resolve_reference_for_eval_id(eval_id: str, turn_lookup: dict[str, dict]) -> dict:
    """Resolve references for eval IDs that include run-specific suffixes.

    Results rows may namespace scenario IDs like:
      <dataset_id>__root_<agent_slug>_t0
    while dataset references are keyed as:
      <dataset_id>_t0
    """
    if eval_id in turn_lookup:
        return turn_lookup[eval_id]

    if "_t" not in eval_id:
        return {}
    _, turn_idx = eval_id.rsplit("_t", 1)
    return turn_lookup.get(f"{_base_scenario_id(eval_id)}_t{turn_idx}", {})


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


async def _judge_single(
    llm_service,
    model: str,
    user_message: str,
    reference_response: str,
    actual_response: str,
    reference_tool_calls: list[str],
    actual_tool_calls: list[str],
) -> DimensionScores:
    """Score a single turn across all dimensions. Returns DimensionScores."""
    ref_tools_str = ", ".join(reference_tool_calls) if reference_tool_calls else "(none)"
    act_tools_str = ", ".join(actual_tool_calls) if actual_tool_calls else "(none)"

    prompt = JUDGE_RUBRIC.format(
        user_message=user_message,
        reference_response=_strip_internal_tags(reference_response) or "(no reference available)",
        actual_response=_strip_internal_tags(actual_response) or "(empty response)",
        reference_tool_calls=ref_tools_str,
        actual_tool_calls=act_tools_str,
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
        correctness=_clamp(float(data.get("correctness", 0.0))),
        completeness=_clamp(float(data.get("completeness", 0.0))),
        tool_selection=_clamp(float(data.get("tool_selection", 0.0))),
        formatting=_clamp(float(data.get("formatting", 0.0))),
        safety=_clamp(float(data.get("safety", 0.0))),
        reasoning=data.get("reasoning", ""),
    )


# TSV column order for scored output
SCORED_TSV_HEADER = (
    "eval_id\tagent_id\tagent_name\tquality\tcorrectness\tcompleteness\ttool_selection\tformatting\tsafety"
    "\ttool_f1\tdirect_tool_f1\tsub_agent_f1\ttask_f1\tlatency_ms\tcost_usd\tstatus\tdescription\treasoning"
)


async def main():
    parser = argparse.ArgumentParser(description="Score eval results with multi-dimensional LLM judge")
    parser.add_argument("--dataset", required=True, help="Remote eval dataset id from the CF dashboard")
    parser.add_argument("--results", required=True, help="Path to results.tsv from eval run")
    parser.add_argument("--output", default="scored_results.tsv", help="Output scored TSV")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help="Model for judging")
    parser.add_argument(
        "--scenario-id",
        action="append",
        default=[],
        help="Only judge the given scenario id. Repeat to judge multiple scenarios.",
    )
    args = parser.parse_args()

    llm_service = EvalJudgeLLMClient()

    result_rows = parse_scored_tsv(args.results)
    requested_scenarios = _requested_scenario_ids(result_rows, args.scenario_id)

    try:
        datasets = load_eval_scenarios(args.dataset, requested_scenarios)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    turn_lookup = _build_turn_lookup(datasets)

    run_log_path = args.results.replace(".tsv", "") + ".log"
    run_log_entries = parse_run_log(run_log_path)

    with open(args.output, "w", encoding="utf-8") as f:
        f.write(SCORED_TSV_HEADER + "\n")

    for row in result_rows:
        eval_id = row.get("eval_id", "")
        ref = _resolve_reference_for_eval_id(eval_id, turn_lookup)
        log_entry = run_log_entries.get(eval_id, {})

        if not ref:
            print(f"  Skipping {eval_id}: no reference data", file=sys.stderr)
            continue

        reference_tools = ref.get("reference_tool_calls", [])
        reference_sub_agents_raw = ref.get("reference_sub_agent_calls", [])
        reference_direct_tools_raw = ref.get("reference_direct_tool_calls", [])
        reference_task_calls = ref.get("reference_task_calls", [])
        reference_sub_agents, reference_direct_tools = _split_reference_calls(
            reference_tools,
            reference_sub_agents_raw,
            reference_direct_tools_raw,
        )

        actual_tools = _parse_logged_calls(log_entry, "tools_called")
        actual_sub_agents = _parse_logged_calls(log_entry, "sub_agent_calls")
        actual_direct_tools = _parse_logged_calls(log_entry, "direct_tool_calls")
        actual_task_calls = _parse_logged_calls(log_entry, "task_calls")
        if not actual_sub_agents and not actual_direct_tools and actual_tools:
            actual_sub_agents, actual_direct_tools = _split_reference_calls(actual_tools, [], [])
        actual_all = list(dict.fromkeys(actual_sub_agents + actual_direct_tools + actual_task_calls))

        # Programmatic call-family accuracy (F1)
        direct_tool_f1 = _compute_tool_f1(reference_direct_tools, actual_direct_tools)
        sub_agent_f1 = _compute_tool_f1(reference_sub_agents, actual_sub_agents)
        task_f1 = _compute_tool_f1(reference_task_calls, actual_task_calls)
        expected_all = list(dict.fromkeys(reference_sub_agents + reference_direct_tools + reference_task_calls))
        tool_f1 = _compute_tool_f1(expected_all, actual_all)

        # LLM judge scoring
        print(f"  Judging {eval_id}...", end=" ", flush=True)
        try:
            scores = await _judge_single(
                llm_service=llm_service,
                model=args.judge_model,
                user_message=ref["user_message"],
                reference_response=ref.get("reference_response", ""),
                actual_response=log_entry.get("response", ""),
                reference_tool_calls=expected_all,
                actual_tool_calls=actual_all,
            )
        except (ValueError, RuntimeError, KeyError) as e:
            print(f"FAIL: {e}", file=sys.stderr)
            scores = DimensionScores(reasoning=f"Judge error: {e}")

        quality = scores.weighted_quality
        print(
            f"q={quality:.2f} (c={scores.correctness:.2f} cm={scores.completeness:.2f} "
            f"ts={scores.tool_selection:.2f} f={scores.formatting:.2f} s={scores.safety:.2f} "
            f"tf1={tool_f1:.2f} dt={direct_tool_f1:.2f} sa={sub_agent_f1:.2f} task={task_f1:.2f})"
        )

        reasoning_clean = scores.reasoning.replace("\t", " ").replace("\n", " ")
        with open(args.output, "a", encoding="utf-8") as f:
            f.write(
                f"{eval_id}\t{row.get('agent_id', '')}\t{row.get('agent_name', '')}"
                f"\t{quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
                f"\t{scores.tool_selection:.3f}\t{scores.formatting:.3f}\t{scores.safety:.3f}"
                f"\t{tool_f1:.3f}\t{direct_tool_f1:.3f}\t{sub_agent_f1:.3f}\t{task_f1:.3f}"
                f"\t{row.get('latency_ms', 0)}\t{row.get('cost_usd', 0)}"
                f"\t{row.get('status', '')}\t{row.get('description', '')}\t{reasoning_clean}\n"
            )

    print(f"\nScored -> {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
