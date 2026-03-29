"""Score eval results using a multi-dimensional LLM judge + programmatic tool accuracy.

Usage:
    python -m scripts.eval.judge \
        --dataset eval_datasets/test.json \
        --results results.tsv \
        --output scored_results.tsv
"""

import argparse
import asyncio
import json
import os
import re
import sys

from scripts.eval.judge_prompts import JUDGE_RESPONSE_FORMAT, JUDGE_RUBRIC, JUDGE_SYSTEM_PROMPT
from scripts.eval.models import DimensionScores, EvalDataset

DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")

_ARTIFACT_MARKER = re.compile(r"\[artifact:[^\]]*\]")
_CACHE_REF_TAG = re.compile(r"<\w+\s+ref=\"cr_[a-f0-9]+\"\s*/>")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")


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


def _parse_run_log(log_path: str) -> dict[str, dict]:
    """Parse run.log into a dict keyed by eval_id_tN."""
    entries: dict[str, dict] = {}
    if not os.path.exists(log_path):
        return entries

    with open(log_path) as f:
        content = f.read()

    blocks = re.split(r"^--- (\S+) ---$", content, flags=re.MULTILINE)
    i = 1
    while i < len(blocks) - 1:
        entry_id = blocks[i].strip()
        body = blocks[i + 1].strip()
        entry: dict[str, str] = {}
        for line in body.split("\n"):
            if line.startswith("---"):
                break
            if ": " in line:
                k, v = line.split(": ", 1)
                entry[k.strip()] = v.strip()
        entries[entry_id] = entry
        i += 2

    return entries


def _parse_results_tsv(tsv_path: str) -> list[dict]:
    rows = []
    with open(tsv_path) as f:
        header = f.readline().strip().split("\t")
        for line in f:
            values = line.strip().split("\t")
            if len(values) >= len(header):
                rows.append(dict(zip(header, values, strict=False)))
    return rows


def _build_turn_lookup(datasets: list[EvalDataset]) -> dict[str, dict]:
    lookup: dict[str, dict] = {}
    for ds in datasets:
        for i, turn in enumerate(ds.turns):
            key = f"{ds.id}_t{i}"
            lookup[key] = {
                "user_message": turn.user_message,
                "reference_response": turn.reference_response,
                "reference_tool_calls": turn.reference_tool_calls,
            }
    return lookup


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
    "eval_id\tquality\tcorrectness\tcompleteness\ttool_selection\tformatting\tsafety"
    "\ttool_f1\tlatency_ms\tcost_usd\tstatus\tdescription\treasoning"
)


async def main():
    parser = argparse.ArgumentParser(description="Score eval results with multi-dimensional LLM judge")
    parser.add_argument("--dataset", required=True, help="Path to eval dataset JSON")
    parser.add_argument("--results", required=True, help="Path to results.tsv from eval run")
    parser.add_argument("--output", default="scored_results.tsv", help="Output scored TSV")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help="Model for judging")
    args = parser.parse_args()

    from framework.llm.litellm_service import LiteLLMService

    llm_service = LiteLLMService()

    with open(args.dataset) as f:
        raw = json.load(f)
    datasets = [EvalDataset(**d) for d in raw] if isinstance(raw, list) else [EvalDataset(**raw)]

    turn_lookup = _build_turn_lookup(datasets)
    result_rows = _parse_results_tsv(args.results)

    run_log_path = args.results.replace(".tsv", "") + ".log"
    run_log_entries = _parse_run_log(run_log_path)

    with open(args.output, "w") as f:
        f.write(SCORED_TSV_HEADER + "\n")

    for row in result_rows:
        eval_id = row.get("eval_id", "")
        ref = turn_lookup.get(eval_id, {})
        log_entry = run_log_entries.get(eval_id, {})

        if not ref:
            print(f"  Skipping {eval_id}: no reference data", file=sys.stderr)
            continue

        # Parse actual tool calls from the run log
        actual_tools_raw = log_entry.get("tools_called", "none")
        actual_tools = [t.strip() for t in actual_tools_raw.split(",") if t.strip() and t.strip() != "none"]
        reference_tools = ref.get("reference_tool_calls", [])

        # Programmatic tool accuracy (F1)
        tool_f1 = _compute_tool_f1(reference_tools, actual_tools)

        # LLM judge scoring
        print(f"  Judging {eval_id}...", end=" ", flush=True)
        try:
            scores = await _judge_single(
                llm_service=llm_service,
                model=args.judge_model,
                user_message=ref["user_message"],
                reference_response=ref.get("reference_response", ""),
                actual_response=log_entry.get("response", ""),
                reference_tool_calls=reference_tools,
                actual_tool_calls=actual_tools,
            )
        except Exception as e:
            print(f"FAIL: {e}", file=sys.stderr)
            scores = DimensionScores(reasoning=f"Judge error: {e}")

        quality = scores.weighted_quality
        print(
            f"q={quality:.2f} (c={scores.correctness:.2f} cm={scores.completeness:.2f} "
            f"ts={scores.tool_selection:.2f} f={scores.formatting:.2f} s={scores.safety:.2f} "
            f"tf1={tool_f1:.2f})"
        )

        reasoning_clean = scores.reasoning.replace("\t", " ").replace("\n", " ")
        with open(args.output, "a") as f:
            f.write(
                f"{eval_id}\t{quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
                f"\t{scores.tool_selection:.3f}\t{scores.formatting:.3f}\t{scores.safety:.3f}"
                f"\t{tool_f1:.3f}\t{row.get('latency_ms', 0)}\t{row.get('cost_usd', 0)}"
                f"\t{row.get('status', '')}\t{row.get('description', '')}\t{reasoning_clean}\n"
            )

    print(f"\nScored -> {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
