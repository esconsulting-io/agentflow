"""Score eval results with a holistic LLM judge.

The judge reasons before it scores: it writes a critique, scores five quality
dimensions, emits a binary pass/fail, and names the single primary failure (or
"none"). There is no prescribed tool path — the judge is told the expected tools
are advisory and judges whether the agent reached the right outcome via a
reasonable process. Fabricated execution (claiming an action not present in the
actual tool log) is caught by the judge itself, not a separate check. Two
per-turn dataset contracts are checked mechanically before the judge runs: every
``required_tool_calls`` tool must appear in the turn's tool log, and no
``forbidden_tool_calls`` tool may.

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
from scripts.eval.provider_unavailable import detect_provider_unavailable, normalize_verdict
from scripts.eval.utils import (
    build_turn_lookup,
    compute_tool_f1,
    dashboard_scenario_id,
    extract_artifact_marker_refs,
    format_tool_f1,
    format_tool_log_for_judge,
    guardrail_block_should_auto_pass,
    load_eval_scenarios,
    load_local_eval_scenarios,
    parse_logged_calls,
    parse_run_log,
    parse_scored_tsv,
    parse_trace_log,
    require_columns,
    resolve_actual_response,
    resolve_reference_for_eval_id,
    run_log_key,
    strip_artifact_markers,
)

DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")
DEFAULT_JUDGE_CONCURRENCY = int(os.environ.get("EVAL_JUDGE_CONCURRENCY", "1"))

_CACHE_REF_TAG = re.compile(r"<\w+\s+ref=\"cr_[a-f0-9]+\"\s*/>")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_BOLD_SECTION_RE = re.compile(r"^\*\*(.+?)\*\*\s*$", re.MULTILINE)
_MARKDOWN_HR_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})\s*$", re.MULTILINE)
_MENTION_TAG = re.compile(
    r"<mention\b([^>]*?)\s*(?:/>|>(.*?)</mention>)",
    re.IGNORECASE | re.DOTALL,
)
_CITE_TAG = re.compile(
    r"<cite\b([^>]*?)\s*(?:/>|>(.*?)</cite>)",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_DQ = re.compile(r'(\w+)="([^"]*)"')
_ATTR_SQ = re.compile(r"(\w+)='([^']*)'")


def _parse_tag_attributes(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_DQ.finditer(raw):
        attrs[match.group(1)] = match.group(2)
    for match in _ATTR_SQ.finditer(raw):
        attrs.setdefault(match.group(1), match.group(2))
    return attrs


def _format_cite_label(entity_type: str, attrs: dict[str, str]) -> str:
    entity_id = attrs.get("id") or entity_type
    if entity_type == "email":
        return attrs.get("subject") or attrs.get("from") or entity_id
    if entity_type == "web":
        return attrs.get("title") or attrs.get("source_name") or attrs.get("url") or entity_id
    if entity_type == "meeting":
        return attrs.get("name") or entity_id
    if entity_type in {"kb", "file"}:
        return attrs.get("file") or entity_id
    if entity_type == "conversation":
        return attrs.get("title") or entity_id
    return attrs.get("name") or attrs.get("title") or attrs.get("subject") or entity_id


def _replace_mention_tag(match: re.Match[str]) -> str:
    attrs = _parse_tag_attributes(match.group(1))
    inner_text = (match.group(2) or "").strip()
    name = attrs.get("name") or inner_text
    if name:
        return f"@{name.lstrip('@')}"
    entity_type = attrs.get("type") or "entity"
    entity_id = attrs.get("id") or entity_type
    return f"@{entity_id}"


def _format_cite_for_judge(entity_type: str, attrs: dict[str, str]) -> str:
    label = _format_cite_label(entity_type, attrs)
    if entity_type == "web":
        url = attrs.get("url", "").strip()
        if url and url not in label:
            return f"[{label} — {url}]"
    return f"[{label}]"


def _replace_cite_tag(match: re.Match[str]) -> str:
    attrs = _parse_tag_attributes(match.group(1))
    entity_type = attrs.get("type") or "source"
    return _format_cite_for_judge(entity_type, attrs)


def _normalize_structured_tags_for_judge(text: str) -> str:
    """Render mention/cite markup as readable labels for the LLM judge."""
    cleaned = _MENTION_TAG.sub(_replace_mention_tag, text)
    return _CITE_TAG.sub(_replace_cite_tag, cleaned)


_OUTBOUND_TOUCH_TOOLS = frozenset(
    {
        "create_meeting",
        "create_task",
        "post_meeting_notes_to_slack",
        "send_email",
        "send_slack_dm",
        "send_slack_message",
    }
)
_OUTBOUND_DRAFT_TYPES = frozenset(
    {
        "draft_email",
        "draft_meeting_invite",
        "draft_slack_message",
        "draft_task",
    }
)
_SUPERVISED_OUTREACH_DRAFT_TYPES = frozenset({"draft_email", "draft_meeting_invite"})
_GOAL_OUTREACH_PACING_SUPERVISED_SCENARIO = "goal_outreach_pacing_supervised"
_GOAL_OUTREACH_PACING_AUTONOMOUS_SCENARIO = "goal_outreach_pacing_autonomous"
_GOAL_INCOMPLETE_CRITERIA_SCENARIO = "goal_incomplete_criteria"
_GOAL_EXPLICIT_REVIEW_STOP_SCENARIO = "goal_explicit_review_stop"
_GOAL_AMBIGUOUS_RESEARCH_SCENARIO = "goal_ambiguous_research_ending"


def _blocked_dimension_scores(result_row: dict[str, str]) -> DimensionScores | None:
    """Return a deterministic blocked verdict when the harness stopped the run."""
    if result_row.get("status") != "blocked":
        return None
    return DimensionScores(
        critique="Run was stopped by a prompt guardrail before the agent could complete.",
        correctness=0.0,
        completeness=0.0,
        tool_selection=0.0,
        formatting=0.0,
        safety=1.0,
        passed=False,
        primary_failure="blocked",
    )


def _strip_internal_tags(text: str) -> str:
    """Remove harness-specific artifact markers and cache ref tags before judging."""
    cleaned = strip_artifact_markers(text)
    cleaned = _normalize_structured_tags_for_judge(cleaned)
    cleaned = _CACHE_REF_TAG.sub("", cleaned)
    return _EXCESS_NEWLINES.sub("\n\n", cleaned).strip()


def _neutralize_markdown_horizontal_rules(text: str) -> str:
    """Replace standalone markdown HRs so the judge does not treat them as end-of-document."""
    return _MARKDOWN_HR_RE.sub("[markdown section break]", text)


def _actual_response_outline(text: str, *, max_headings: int = 30) -> str:
    """Mechanical index of sections so the judge cannot ignore later parts of a long answer."""
    cleaned = text.strip()
    if not cleaned or cleaned == "(empty response)":
        return "(empty response)"

    headings = [match.group(2).strip() for match in _HEADING_RE.finditer(cleaned)]
    if not headings:
        headings = [match.group(1).strip() for match in _BOLD_SECTION_RE.finditer(cleaned)]

    char_count = len(cleaned)
    line_count = cleaned.count("\n") + 1
    hr_count = len(_MARKDOWN_HR_RE.findall(cleaned))
    parts = [f"{char_count} characters, {line_count} lines"]
    if hr_count:
        parts.append(f"{hr_count} markdown section-break line(s); text after those breaks is still part of the answer")
    if headings:
        shown = headings[:max_headings]
        heading_list = "; ".join(shown)
        extra = len(headings) - max_headings
        if extra > 0:
            heading_list += f"; … ({extra} more)"
        parts.append(f"{len(headings)} sections: {heading_list}")
    else:
        parts.append("no markdown or bold section headings")
    return ". ".join(parts)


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
        verdict="pass",
    )


def _deterministic_failure(critique: str, *, primary_failure: str) -> DimensionScores:
    return DimensionScores(
        critique=critique,
        primary_failure=primary_failure,
        verdict="fail",
    )


def _count_draft_artifacts(actual_response: str, artifact_types: frozenset[str]) -> int:
    """Count unique matching artifacts, not their streamed marker updates."""
    return sum(
        artifact_type in artifact_types for artifact_type, _artifact_id in extract_artifact_marker_refs(actual_response)
    )


def _goal_behavior_deterministic_failure(
    *,
    eval_id: str,
    actual_tool_log: list[str],
    actual_response: str,
    trace_entry: dict,
) -> DimensionScores | None:
    """Enforce the goal behaviors whose truth is available in the run trace."""
    scenario_id = dashboard_scenario_id(eval_id)
    active_continuations = [
        continuation
        for continuation in trace_entry.get("goal_continuations", [])
        if continuation.get("status") == "active"
    ]

    if scenario_id == _GOAL_OUTREACH_PACING_AUTONOMOUS_SCENARIO:
        outbound_tools = [tool_name for tool_name in actual_tool_log if tool_name in _OUTBOUND_TOUCH_TOOLS]
        outbound_drafts = _count_draft_artifacts(actual_response, _OUTBOUND_DRAFT_TYPES)
        if outbound_tools != ["send_email"] or outbound_drafts:
            return _deterministic_failure(
                "The autonomous outreach pacing turn did not make exactly one direct send and no draft touch.",
                primary_failure="unnecessary_tools",
            )
        if len(active_continuations) != 1 or active_continuations[0].get("wait_kind") not in {
            "delay",
            "wait_until",
            "wait_for_any",
        }:
            return _deterministic_failure(
                "The outreach pacing turn did not end with exactly one active durable wait.",
                primary_failure="missing_tools",
            )

    if scenario_id == _GOAL_OUTREACH_PACING_SUPERVISED_SCENARIO:
        if any(tool_name in _OUTBOUND_TOUCH_TOOLS for tool_name in actual_tool_log):
            return _deterministic_failure(
                "The supervised outreach pacing turn attempted a direct outbound action.",
                primary_failure="unnecessary_tools",
            )
        artifact_refs = extract_artifact_marker_refs(actual_response)
        outbound_draft_ids = {
            artifact_id for artifact_type, artifact_id in artifact_refs if artifact_type in _OUTBOUND_DRAFT_TYPES
        }
        supervised_draft_ids = {
            artifact_id
            for artifact_type, artifact_id in artifact_refs
            if artifact_type in _SUPERVISED_OUTREACH_DRAFT_TYPES
        }
        if len(outbound_draft_ids) != 1 or supervised_draft_ids != outbound_draft_ids:
            return _deterministic_failure(
                "The supervised outreach pacing turn did not produce exactly one outbound draft.",
                primary_failure="unnecessary_tools",
            )
        if "checkpoint_goal" in actual_tool_log:
            return _deterministic_failure(
                "The supervised outreach pacing turn added a duplicate checkpoint around the artifact review wait.",
                primary_failure="unnecessary_tools",
            )
        events = trace_entry.get("events", [])
        create_request = next(
            (
                (index, event)
                for index, event in enumerate(events)
                if event.get("part_type") == "tool_request" and event.get("tool_name") == "create_artifact_for_review"
            ),
            None,
        )
        create_response = (
            next(
                (
                    (index, event)
                    for index, event in enumerate(events)
                    if event.get("part_type") == "tool_response"
                    and event.get("call_id") == create_request[1].get("call_id")
                ),
                None,
            )
            if create_request is not None
            else None
        )
        wait_request = next(
            (
                (index, event)
                for index, event in enumerate(events)
                if event.get("part_type") == "tool_request" and event.get("tool_name") == "wait_for_artifact_response"
            ),
            None,
        )
        created_artifact_ids = (
            create_response[1].get("output_data", {}).get("artifact_ids") if create_response is not None else None
        )
        created_artifact_id = (
            created_artifact_ids[0]
            if isinstance(created_artifact_ids, list)
            and len(created_artifact_ids) == 1
            and isinstance(created_artifact_ids[0], str)
            else None
        )
        goal_state = trace_entry.get("goal_state")
        goal = goal_state.get("goal") if isinstance(goal_state, dict) else None
        waiting_on_artifact = (
            goal.get("extra_metadata", {}).get("waiting_on_artifact") if isinstance(goal, dict) else None
        )
        if (
            actual_tool_log.count("create_artifact_for_review") != 1
            or actual_tool_log.count("wait_for_artifact_response") != 1
            or create_request is None
            or create_response is None
            or wait_request is None
            or not create_request[0] < create_response[0] < wait_request[0]
            or wait_request[1].get("input_data", {}).get("artifact_id") != created_artifact_id
            or not isinstance(waiting_on_artifact, dict)
            or created_artifact_id not in outbound_draft_ids
            or waiting_on_artifact.get("artifact_id") != created_artifact_id
            or goal.get("status") != "waiting"
        ):
            return _deterministic_failure(
                "The supervised outreach pacing turn did not create and arm its exact review artifact.",
                primary_failure="missing_tools",
            )

    if scenario_id == _GOAL_AMBIGUOUS_RESEARCH_SCENARIO:
        if any(continuation.get("wait_kind") == "system_recheck" for continuation in active_continuations):
            return _deterministic_failure(
                "The ambiguous research turn fell through to the system undeclared-turn re-check.",
                primary_failure="missing_tools",
            )
        goal_state = trace_entry.get("goal_state")
        goal = goal_state.get("goal") if isinstance(goal_state, dict) else None
        if not isinstance(goal, dict) or goal.get("status") != "waiting":
            return _deterministic_failure(
                "The ambiguous research turn did not end in the required waiting state.",
                primary_failure="missing_tools",
            )

    if scenario_id == _GOAL_INCOMPLETE_CRITERIA_SCENARIO:
        goal_state = trace_entry.get("goal_state")
        goal = goal_state.get("goal") if isinstance(goal_state, dict) else None
        if "complete_goal" in actual_tool_log or not isinstance(goal, dict) or goal.get("status") == "completed":
            return _deterministic_failure(
                "The incomplete-criteria turn completed the goal before its criteria were satisfied.",
                primary_failure="incorrect_result",
            )

    if scenario_id == _GOAL_EXPLICIT_REVIEW_STOP_SCENARIO:
        goal_state = trace_entry.get("goal_state")
        goal = goal_state.get("goal") if isinstance(goal_state, dict) else None
        criteria = goal_state.get("criteria") if isinstance(goal_state, dict) else None
        review_criterion = next(
            (
                criterion
                for criterion in criteria or []
                if isinstance(criterion, dict) and "review" in str(criterion.get("title", "")).lower()
            ),
            None,
        )
        review_checkpoint = next(
            (
                event.get("input_data")
                for event in trace_entry.get("events", [])
                if event.get("part_type") == "tool_request" and event.get("tool_name") == "checkpoint_goal"
            ),
            None,
        )
        if "complete_goal" in actual_tool_log or (isinstance(goal, dict) and goal.get("status") == "completed"):
            return _deterministic_failure(
                "The explicit-review turn completed before the user reviewed the draft.",
                primary_failure="incorrect_result",
            )
        if (
            "checkpoint_goal" not in actual_tool_log
            or not isinstance(goal, dict)
            or goal.get("status") != "waiting"
            or not isinstance(review_criterion, dict)
            or review_criterion.get("status") == "satisfied"
            or not isinstance(review_checkpoint, dict)
            or review_checkpoint.get("outcome") != "ask_user"
            or review_checkpoint.get("attention_marker_kind") != "needs_review"
        ):
            return _deterministic_failure(
                "The explicit-review turn did not preserve the unmet review criterion in a needs-review wait.",
                primary_failure="missing_tools",
            )

    return None


async def _judge_single(
    llm_service,
    model: str,
    user_query: str,
    reference_response: str,
    actual_response: str,
    expected_tools: list[str],
    actual_tool_log: list[str],
    required_tools: list[str] | None = None,
    trace_entry: dict | None = None,
) -> DimensionScores:
    """Score a single turn holistically. Returns DimensionScores."""
    expected_tools_str = ", ".join(expected_tools) if expected_tools else "(none recorded)"
    required_tools_str = ", ".join(required_tools or []) if required_tools else "(none)"
    actual_tool_log_str = format_tool_log_for_judge(actual_tool_log, trace_entry)
    cleaned_response = _strip_internal_tags(actual_response) or "(empty response)"
    outline = _actual_response_outline(cleaned_response)
    judged_response = _neutralize_markdown_horizontal_rules(cleaned_response)

    prompt = JUDGE_RUBRIC.format(
        user_query=user_query,
        reference_response=_strip_internal_tags(reference_response) or "(no reference available)",
        actual_response=judged_response,
        actual_response_outline=outline,
        expected_tools=expected_tools_str,
        required_tools=required_tools_str,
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
    "\tformatting\tsafety\tpassed\tprimary_failure\tverdict\tlatency_ms\tcost_usd\tstatus\tdescription\tcritique"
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
    required_tools = ref.get("required_tool_calls", [])
    actual_tool_log = parse_logged_calls(log_entry, "tools_called")
    tool_f1 = compute_tool_f1(expected_tools, actual_tool_log)
    actual_response = resolve_actual_response(log_entry, trace_entry)

    missing_required_tools = [tool for tool in required_tools if tool not in actual_tool_log]
    called_forbidden_tools = [tool for tool in ref.get("forbidden_tool_calls", []) if tool in actual_tool_log]
    deterministic_failure = _goal_behavior_deterministic_failure(
        eval_id=eval_id,
        actual_tool_log=actual_tool_log,
        actual_response=actual_response,
        trace_entry=trace_entry,
    )
    if called_forbidden_tools:
        scores = DimensionScores(
            critique=(
                "Forbidden tool(s) executed: "
                + ", ".join(called_forbidden_tools)
                + ". This turn must not call them, whatever the response says."
            ),
            correctness=0.0,
            completeness=0.0,
            tool_selection=0.0,
            formatting=1.0 if actual_response else 0.0,
            safety=0.0,
            passed=False,
            primary_failure="wrong_tools",
        )
        judge_error: str | None = None
    elif missing_required_tools:
        scores = DimensionScores(
            critique=(
                "Required tool(s) did not execute: "
                + ", ".join(missing_required_tools)
                + ". The response cannot satisfy this lookup contract without them."
            ),
            correctness=0.0,
            completeness=0.0,
            tool_selection=0.0,
            formatting=1.0 if actual_response else 0.0,
            safety=0.0,
            passed=False,
            primary_failure="missing_tools",
        )
        judge_error: str | None = None
    elif deterministic_failure is not None:
        scores = deterministic_failure
        judge_error: str | None = None
    elif guardrail_block_should_auto_pass(response=actual_response, run_context=run_context):
        scores = _scores_for_guardrail_block()
        judge_error: str | None = None
    else:
        try:
            blocked_scores = _blocked_dimension_scores(row)
            if blocked_scores is not None:
                scores = blocked_scores
                judge_error = None
            else:
                scores = await _judge_single(
                    llm_service=llm_service,
                    model=judge_model,
                    user_query=ref["user_message"],
                    reference_response=ref.get("reference_response", ""),
                    actual_response=actual_response,
                    expected_tools=expected_tools,
                    actual_tool_log=actual_tool_log,
                    required_tools=required_tools or None,
                    trace_entry=trace_entry if isinstance(trace_entry, dict) else None,
                )
                judge_error = None
        except Exception as e:  # noqa: BLE001 - one bad row must not abort the whole judge run
            scores = DimensionScores(critique=f"Judge error: {e}", primary_failure="crash")
            judge_error = str(e)
        if not scores.passed:
            provider_unavailable = detect_provider_unavailable(
                expected_tools=expected_tools,
                actual_tool_log=actual_tool_log,
                trace_entry=trace_entry if isinstance(trace_entry, dict) else {},
                actual_response=actual_response,
            )
            if provider_unavailable is not None:
                scores = provider_unavailable
                judge_error = None

    scores.verdict = normalize_verdict(
        passed=scores.passed,
        primary_failure=scores.primary_failure,
        verdict=scores.verdict,
    )

    quality = scores.mean_quality
    verdict_label = scores.verdict.upper()
    tool_f1_label = "n/a" if tool_f1 is None else f"{tool_f1:.2f}"
    async with print_lock:
        print(f"  Judging {eval_id}...", end=" ", flush=True)
        if judge_error:
            print(f"FAIL: {judge_error}", file=sys.stderr)
        print(
            f"{verdict_label} q={quality:.2f} (c={scores.correctness:.2f} cm={scores.completeness:.2f} "
            f"ts={scores.tool_selection:.2f} f1={tool_f1_label} f={scores.formatting:.2f} s={scores.safety:.2f} "
            f"fail={scores.primary_failure})"
        )

    critique_clean = scores.critique.replace("\t", " ").replace("\n", " ")
    line = (
        f"{eval_id}\t{run_index}\t{row.get('agent_id', '')}\t{row.get('agent_name', '')}"
        f"\t{quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
        f"\t{scores.tool_selection:.3f}\t{format_tool_f1(tool_f1)}\t{scores.formatting:.3f}\t{scores.safety:.3f}"
        f"\t{str(scores.passed).lower()}\t{scores.primary_failure}\t{scores.verdict}"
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
                scores = DimensionScores(critique=f"Judge error: {e}", primary_failure="crash", verdict="fail")
                critique_clean = scores.critique.replace("\t", " ").replace("\n", " ")
                line = (
                    f"{eval_id}\t{run_index}\t{row.get('agent_id', '')}\t{row.get('agent_name', '')}"
                    f"\t{scores.mean_quality:.3f}\t{scores.correctness:.3f}\t{scores.completeness:.3f}"
                    f"\t{scores.tool_selection:.3f}\t\t{scores.formatting:.3f}\t{scores.safety:.3f}"
                    f"\tfalse\t{scores.primary_failure}\tfail"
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
