"""Score eval results using an LLM judge.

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
from scripts.eval.models import EvalDataset

DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")

_ARTIFACT_MARKER = re.compile(r"\[artifact:[^\]]*\]")
_CACHE_REF_TAG = re.compile(r"<\w+\s+ref=\"cr_[a-f0-9]+\"\s*/>")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")


def _strip_internal_tags(text: str) -> str:
    """Remove harness-specific artifact markers and cache ref tags before judging."""
    cleaned = _ARTIFACT_MARKER.sub("", text)
    cleaned = _CACHE_REF_TAG.sub("", cleaned)
    return _EXCESS_NEWLINES.sub("\n\n", cleaned).strip()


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
                rows.append(dict(zip(header, values)))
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


async def _judge_single(llm_service, model: str, user_message: str, reference_response: str, actual_response: str) -> tuple[float, str]:
    """Score a single turn. Returns (quality, reasoning)."""
    prompt = JUDGE_RUBRIC.format(
        user_message=user_message,
        reference_response=_strip_internal_tags(reference_response) or "(no reference available)",
        actual_response=_strip_internal_tags(actual_response) or "(empty response)",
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
    quality = max(0.0, min(1.0, float(data.get("quality", 0.0))))
    reasoning = data.get("reasoning", "")
    return quality, reasoning


async def main():
    parser = argparse.ArgumentParser(description="Score eval results with LLM judge")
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
        f.write("eval_id\tquality\tlatency_ms\tcost_usd\tstatus\tdescription\treasoning\n")

    for row in result_rows:
        eval_id = row.get("eval_id", "")
        ref = turn_lookup.get(eval_id, {})
        log_entry = run_log_entries.get(eval_id, {})

        if not ref:
            print(f"  Skipping {eval_id}: no reference data", file=sys.stderr)
            continue

        print(f"  Judging {eval_id}...", end=" ", flush=True)
        try:
            quality, reasoning = await _judge_single(
                llm_service=llm_service,
                model=args.judge_model,
                user_message=ref["user_message"],
                reference_response=ref.get("reference_response", ""),
                actual_response=log_entry.get("response", ""),
            )
        except Exception as e:
            print(f"FAIL: {e}", file=sys.stderr)
            quality, reasoning = 0.0, f"Judge error: {e}"

        print(f"{quality:.2f}")

        reasoning_clean = reasoning.replace("\t", " ").replace("\n", " ")
        with open(args.output, "a") as f:
            f.write(
                f"{eval_id}\t{quality:.3f}\t{row.get('latency_ms', 0)}\t"
                f"{row.get('cost_usd', 0)}\t{row.get('status', '')}\t"
                f"{row.get('description', '')}\t{reasoning_clean}\n"
            )

    print(f"\nScored -> {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
