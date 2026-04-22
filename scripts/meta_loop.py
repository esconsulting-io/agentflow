"""Autonomous meta-improvement loop for AgentFlow agents.

Reads meta/program.md, runs eval benchmarks, diagnoses failures,
generates improvement proposals, and manages the keep/discard cycle.

Usage:
    # Interactive mode (prints proposals, waits for human/meta-agent):
    uv run python -m scripts.meta_loop --dataset meta_benchmark

    # Autonomous mode (invokes claude-code CLI for each iteration):
    uv run python -m scripts.meta_loop \
        --dataset meta_benchmark \
        --autonomous \
        --max-iterations 10

    # Resume from existing baseline:
    uv run python -m scripts.meta_loop \
        --dataset meta_benchmark \
        --baseline-results tmp/evals/scored_baseline.tsv
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time

from scripts.eval.utils import (
    default_eval_artifact_dir,
    default_eval_history_path,
    list_remote_scenarios,
    normalize_dataset_id,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META_DIR = os.path.join(PROJECT_ROOT, "meta")
PROPOSALS_DIR = os.path.join(META_DIR, "proposals")
STATE_FILE = os.path.join(META_DIR, "state.json")
PROGRAM_MD = os.path.join(META_DIR, "program.md")
DEFAULT_HISTORY = default_eval_history_path()
DEFAULT_EVAL_OUTPUT_DIR = default_eval_artifact_dir()

MAX_CONSECUTIVE_DISCARDS = 3

BANNER_WIDTH = 70


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _banner(title: str, char: str = "=") -> None:
    """Print a formatted banner to stdout."""
    line = char * BANNER_WIDTH
    print(f"\n{line}")
    print(f"  {title}")
    print(line)


def _sub_banner(title: str) -> None:
    """Print a sub-section banner."""
    _banner(title, char="-")


def _timestamp() -> str:
    """Return a compact UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _run(cmd: list[str], label: str, cwd: str | None = None, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a subprocess with consistent logging."""
    cwd = cwd or PROJECT_ROOT
    _sub_banner(label)
    print(f"  CMD: {' '.join(cmd)}")

    start = time.perf_counter()
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=capture,
        text=True,
    )
    elapsed = time.perf_counter() - start
    status = "OK" if result.returncode == 0 else f"FAIL (exit {result.returncode})"
    print(f"  [{status}] {label} completed in {elapsed:.1f}s")
    return result


def _git_short_hash() -> str:
    """Return the short git commit hash, or 'unknown'."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def _load_state() -> dict:
    """Load iteration state from meta/state.json, or return defaults."""
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {
        "current_iteration": 0,
        "baseline_tag": None,
        "baseline_scored_tsv": None,
        "history": [],
    }


def _save_state(state: dict) -> None:
    """Persist iteration state to meta/state.json."""
    os.makedirs(META_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)
    print(f"  State saved to {STATE_FILE}")


def _load_program_md() -> str:
    """Read meta/program.md once and return its contents."""
    if not os.path.exists(PROGRAM_MD):
        print(f"WARNING: {PROGRAM_MD} not found. Proposals will lack directive context.", file=sys.stderr)
        return ""
    with open(PROGRAM_MD, encoding="utf-8") as f:
        return f.read()


def _derive_run_log_path(scored_tsv: str) -> str:
    """Derive the run log path from a scored TSV path.

    Convention: scored_<tag>_<ts>.tsv -> results_<tag>_<ts>.log
    Falls back to replacing 'scored_' prefix with 'results_' and .tsv -> .log.
    """
    dirname = os.path.dirname(scored_tsv)
    basename = os.path.basename(scored_tsv)

    # Try the exact naming convention from experiment.py
    if basename.startswith("scored_"):
        log_name = basename.replace("scored_", "results_", 1).replace(".tsv", ".log")
        log_path = os.path.join(dirname, log_name)
        if os.path.exists(log_path):
            return log_path

    # Fallback: look for any .log in the same directory
    for entry in os.listdir(dirname):
        if entry.endswith(".log"):
            return os.path.join(dirname, entry)

    # Last resort: return the conventional path even if it does not exist yet
    return scored_tsv.replace(".tsv", ".log")


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------


def run_baseline(
    dataset: str,
    agent_name: str,
    base_url: str | None,
    baseline_tag: str,
    quality_gate: float,
    skip_preflight: bool,
    output_dir: str | None = None,
) -> tuple[str, int]:
    """Run the eval pipeline to establish a baseline.

    Returns (scored_tsv_path, exit_code). Exit code 0 means the baseline
    was established successfully, 2 means pipeline error.
    """
    _banner(f"BASELINE RUN  (tag={baseline_tag})")

    ts = _timestamp()
    out_dir = output_dir or DEFAULT_EVAL_OUTPUT_DIR
    os.makedirs(out_dir, exist_ok=True)

    results_tsv = os.path.join(out_dir, f"results_{baseline_tag}_{ts}.tsv")
    scored_tsv = os.path.join(out_dir, f"scored_{baseline_tag}_{ts}.tsv")

    # Step 1 — eval run
    run_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.run",
        "--dataset",
        dataset,
        "--tag",
        baseline_tag,
        "--output",
        results_tsv,
        "--agent-name",
        agent_name,
    ]
    if base_url:
        run_cmd.extend(["--base-url", base_url])
    if skip_preflight:
        run_cmd.append("--skip-preflight")

    result = _run(run_cmd, "Baseline Eval Run")
    if result.returncode != 0:
        print("ERROR: Baseline eval run failed.", file=sys.stderr)
        return scored_tsv, 2

    # Step 2 — judge
    judge_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.judge",
        "--dataset",
        dataset,
        "--results",
        results_tsv,
        "--output",
        scored_tsv,
    ]
    result = _run(judge_cmd, "Baseline Judge")
    if result.returncode != 0:
        print("ERROR: Baseline judge scoring failed.", file=sys.stderr)
        return scored_tsv, 2

    # Step 3 — report (baseline against itself, just to record in history)
    report_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.report",
        "--results",
        scored_tsv,
        "--compare",
        baseline_tag,
        baseline_tag,
        "--quality-gate",
        str(quality_gate),
        "--history",
        DEFAULT_HISTORY,
        "--commit",
        _git_short_hash(),
        "--description",
        f"Baseline established: {baseline_tag}",
    ]
    _run(report_cmd, "Baseline Report")

    print(f"\n  Baseline scored results: {scored_tsv}")
    return scored_tsv, 0


def diagnose_failures(
    scored_tsv: str,
    dataset: str,
    quality_gate: float,
) -> dict:
    """Run trajectory diagnosis and return the failure report dict.

    Shells out to ``scripts.eval.trajectory`` to produce a JSON report,
    then loads and returns the parsed dict.
    """
    _banner("TRAJECTORY DIAGNOSIS")

    run_log = _derive_run_log_path(scored_tsv)
    out_dir = os.path.dirname(scored_tsv)
    report_path = os.path.join(out_dir, "trajectory_report.json")

    cmd = [
        sys.executable,
        "-m",
        "scripts.eval.trajectory",
        "--scored",
        scored_tsv,
        "--run-log",
        run_log,
        "--dataset",
        dataset,
        "--quality-gate",
        str(quality_gate),
        "--output",
        report_path,
    ]
    result = _run(cmd, "Trajectory Diagnosis")
    if result.returncode != 0:
        print("WARNING: Trajectory diagnosis exited with non-zero. Continuing with empty report.", file=sys.stderr)
        return {
            "summary": {"total_turns": 0, "below_gate": 0, "failure_rate": 0, "pattern_distribution": []},
            "failures": [],
        }

    with open(report_path, encoding="utf-8") as f:
        return json.load(f)


def _get_tool_context(failures: list[dict]) -> str:
    """Build tool-agent mapping context when failures involve tool selection issues.

    Runs scripts.eval.tool_map to get the current mapping and filters to agents
    referenced in the failures.
    """
    # Collect agent names from failures (from actual and reference tools)
    agents_involved: set[str] = set()
    for f in failures:
        for tool_name in f.get("actual_tools", []) + f.get("reference_tools", []):
            if tool_name.endswith("Agent"):
                agents_involved.add(tool_name)

    try:
        result = subprocess.run(
            [sys.executable, "-m", "scripts.eval.tool_map", "--format", "json"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return ""
        data = json.loads(result.stdout)
        agent_map = data.get("agent_map", {})
    except (OSError, json.JSONDecodeError, subprocess.TimeoutExpired):
        return ""

    lines = ["## Current Tool-Agent Mapping\n"]
    lines.append("Tools assigned to agents involved in failures:\n")

    # Always include MainAgent (it routes)
    agents_involved.add("MainAgent")

    for agent in sorted(agents_involved):
        tools = agent_map.get(agent, [])
        if not tools:
            continue
        lines.append(f"### {agent} ({len(tools)} tools)")
        for t in sorted(tools, key=lambda x: x["name"]):
            desc = t["description"][:100] + "..." if len(t["description"]) > 100 else t["description"]
            lines.append(f"- `{t['name']}`: {desc}")
            lines.append(f"  File: `{t['file']}:{t['line']}`")
        lines.append("")

    return "\n".join(lines)


def generate_proposal(
    failures_report: dict,
    program_md: str,
    iteration_num: int,
    consecutive_discards: int,
) -> str:
    """Generate a structured improvement proposal and write it to meta/proposals/.

    Returns the absolute path to the written proposal markdown file.
    """
    _banner(f"GENERATE PROPOSAL  (iteration {iteration_num})")

    os.makedirs(PROPOSALS_DIR, exist_ok=True)
    proposal_path = os.path.join(PROPOSALS_DIR, f"iteration_{iteration_num}.md")

    summary = failures_report.get("summary", {})
    total = summary.get("total_turns", 0)
    below_gate = summary.get("below_gate", 0)
    failure_rate = summary.get("failure_rate", 0)
    patterns = summary.get("pattern_distribution", [])
    failures = failures_report.get("failures", [])

    # Build pattern analysis section
    pattern_lines = []
    for p in patterns:
        pattern_lines.append(f"- **{p['pattern']}** ({p['count']}x): {p.get('description', '')}")

    # Build per-failure detail (top 5 worst)
    sorted_failures = sorted(failures, key=lambda f: f.get("quality_score", 0))
    detail_lines = []
    for f in sorted_failures[:5]:
        detail_lines.append(
            f"### {f['eval_id']} (quality={f['quality_score']:.2f})\n"
            f"- **User message**: {f.get('user_message', '(unknown)')[:200]}\n"
            f"- **Primary pattern**: {f.get('primary_pattern', 'unknown')}\n"
            f"- **Dimension scores**: {json.dumps(f.get('dimension_scores', {}))}\n"
            f"- **Expected tools**: {f.get('reference_tools', [])}\n"
            f"- **Actual tools**: {f.get('actual_tools', [])}\n"
            f"- **Judge reasoning**: {f.get('reasoning', '(none)')[:300]}\n"
        )

    # Determine recommended approach axis based on dominant pattern
    approach_axis = _recommend_approach(patterns, consecutive_discards)

    # Extract relevant sections from program.md for context
    editable_surface = _extract_section(program_md, "## 2. Editable Surface", "## 3.")
    failure_taxonomy = _extract_section(program_md, "## 5. Failure Taxonomy", "## 6.")

    # Include tool context when failures involve tool selection issues
    tool_patterns = {"wrong_tools", "missing_tools", "unnecessary_tools"}
    has_tool_failures = any(p["pattern"] in tool_patterns for p in patterns)
    tool_context = ""
    if has_tool_failures or consecutive_discards >= MAX_CONSECUTIVE_DISCARDS:
        tool_context = _get_tool_context(failures)

    proposal = textwrap.dedent(f"""\
    # Meta-Loop Improvement Proposal — Iteration {iteration_num}

    Generated: {datetime.now(timezone.utc).isoformat()}

    ## Current State

    - **Total eval turns**: {total}
    - **Below quality gate**: {below_gate} ({failure_rate:.0%})
    - **Consecutive discards**: {consecutive_discards}

    ## Failure Pattern Distribution

    {chr(10).join(pattern_lines) if pattern_lines else "No failures detected — all turns pass the quality gate."}

    ## Worst Performing Turns

    {chr(10).join(detail_lines) if detail_lines else "N/A"}

    ## Recommended Approach

    {approach_axis}

    {tool_context}

    ## Editable Surface Reference

    {editable_surface[:3000] if editable_surface else "(meta/program.md not available)"}

    ## Failure Taxonomy Reference

    {failure_taxonomy[:2000] if failure_taxonomy else "(meta/program.md not available)"}

    ## Instructions for Meta-Agent

    1. Read the failure patterns and worst-performing turns above.
    2. Pick ONE logical change that addresses the dominant failure pattern.
    3. Modify ONLY files from the editable surface (Section 2 of program.md).
    4. Do NOT modify files in the fixed boundary (Section 3 of program.md).
    5. Make the smallest change that could plausibly improve the weakest area.
    6. For tool-related failures, consider changing tool `description` or `agent` assignment
       in the `@tool()` decorator — not just prompt blocks.
    7. After making changes, the eval pipeline will run automatically.
    """)

    with open(proposal_path, "w", encoding="utf-8") as f:
        f.write(proposal)

    print(f"  Proposal written to {proposal_path}")
    return proposal_path


def _recommend_approach(patterns: list[dict], consecutive_discards: int) -> str:
    """Choose an approach axis based on failure patterns and discard history."""
    if consecutive_discards >= MAX_CONSECUTIVE_DISCARDS:
        return (
            f"WARNING: {consecutive_discards} consecutive discards detected. "
            "Previous approach axis is not working. **Switch to a different lever type**:\n"
            "- **Tool-level changes**: Edit `description=` or `agent=` in `@tool()` decorators "
            "in `tools/**/*.py` to fix tool selection (see tool mapping below)\n"
            "- **LLM configuration**: Adjust temperature, reasoning_effort, or model in agent decorators\n"
            "- **Simplification**: Remove unused prompt blocks to reduce token spend and noise\n"
            "- **Agent capability toggles**: Try enable_planning=True or enable_reflection=True\n"
            "- Do NOT repeat the same kind of prompt block edit that was already discarded"
        )

    if not patterns:
        return (
            "All turns pass the quality gate. Consider:\n"
            "- Running a simplification pass to reduce prompt complexity\n"
            "- Lowering temperature for more consistent outputs\n"
            "- Removing unused prompt blocks to reduce token spend"
        )

    # Priority order from meta/program.md Section 8
    top_pattern = patterns[0]["pattern"]
    count = patterns[0]["count"]

    approach_map = {
        "safety_violation": (
            f"PRIORITY: {count}x safety violations detected. Fix immediately.\n"
            "Levers: SOUL/CONSTITUTION blocks, safety instructions, grounding rules, KB assignments."
        ),
        "crash": (
            f"PRIORITY: {count}x crashes/empty responses. Likely a structural issue.\n"
            "Levers: error_handling block, max_tokens, tool descriptions, agent configuration."
        ),
        "misunderstood_intent": (
            f"Found {count}x misunderstood-intent failures.\n"
            "Levers: System prompt clarity, few-shot examples, SOUL/INSTRUCTIONS blocks, "
            "sub-agent descriptions."
        ),
        "wrong_tools": (
            f"Found {count}x wrong-tool-selection failures.\n"
            "Levers (in priority order):\n"
            "1. **Tool descriptions** — Edit `description=` in `@tool()` decorators in `tools/**/*.py` "
            "to make the tool's purpose clearer to the LLM\n"
            "2. **Tool agent assignments** — Edit `agent=` in `@tool()` to move a tool to the right agent\n"
            "3. **tool_guidance prompt block** — Adjust tool usage instructions\n"
            "4. **MainAgent routing prompt** — Improve sub-agent delegation descriptions\n"
            "(See tool mapping below for current assignments)"
        ),
        "missing_tools": (
            f"Found {count}x missing-tool failures.\n"
            "Levers (in priority order):\n"
            "1. **Tool agent assignments** — The tool may not be assigned to the agent that needs it. "
            "Edit `agent=` in the `@tool()` decorator in `tools/**/*.py`\n"
            "2. **Tool descriptions** — The LLM may not recognize the tool as relevant. "
            "Edit `description=` in `@tool()`\n"
            "3. **tool_guidance prompt block** — Add explicit instructions to use specific tools\n"
            "4. **KB assignments** — Attach the right knowledge base to the agent "
            "via the `agent_knowledge_bases` junction\n"
            "(See tool mapping below for current assignments)"
        ),
        "unnecessary_tools": (
            f"Found {count}x unnecessary-tool-call failures.\n"
            "Levers (in priority order):\n"
            "1. **Tool descriptions** — Tighten `description=` in `@tool()` to narrow when the tool "
            "should be used (add 'Only use when...' clauses)\n"
            "2. **tool_guidance prompt block** — Add guidance on when NOT to call tools\n"
            "3. **reasoning_effort** — Increase to `medium` or `high` for better judgment\n"
            "4. **Temperature** — Lower temperature for less exploratory tool calling"
        ),
        "hallucination": (
            f"Found {count}x hallucination failures.\n"
            "Levers: CONSTITUTION block grounding rules, "
            "knowledge_bases assignments, safety instructions."
        ),
        "incomplete": (
            f"Found {count}x incomplete-response failures.\n"
            "Levers: max_tokens increase, INSTRUCTIONS block, completeness emphasis, "
            "enable_planning=True."
        ),
        "bad_format": (
            f"Found {count}x bad-format failures.\n"
            "Levers: ANSWER_FORMAT block, UI blocks, formatting examples in context/examples.py."
        ),
    }

    return approach_map.get(
        top_pattern,
        f"Found {count}x '{top_pattern}' failures. Review the failure taxonomy in program.md "
        "to identify the appropriate lever.",
    )


def _extract_section(text: str, start_marker: str, end_marker: str) -> str:
    """Extract a section of markdown between two heading markers."""
    start = text.find(start_marker)
    if start == -1:
        return ""
    end = text.find(end_marker, start + len(start_marker))
    if end == -1:
        return text[start:]
    return text[start:end].strip()


def run_experiment(
    dataset: str,
    baseline_tag: str,
    experiment_tag: str,
    description: str,
    simpler: bool,
    quality_gate: float,
    agent_name: str,
    base_url: str | None,
    skip_preflight: bool,
    baseline_scored_tsv: str | None = None,
) -> tuple[bool, str | None]:
    """Run the full experiment pipeline (run -> judge -> report).

    Returns (keep, scored_tsv_path). ``keep`` is True for KEEP, False for DISCARD.
    ``scored_tsv_path`` is None if the pipeline errored out.
    """
    _banner(f"EXPERIMENT  (tag={experiment_tag})")

    cmd = [
        sys.executable,
        "-m",
        "scripts.eval.experiment",
        "--dataset",
        dataset,
        "--baseline-tag",
        baseline_tag,
        "--experiment-tag",
        experiment_tag,
        "--description",
        description,
        "--quality-gate",
        str(quality_gate),
        "--agent-name",
        agent_name,
        "--history",
        DEFAULT_HISTORY,
    ]
    if base_url:
        cmd.extend(["--base-url", base_url])
    if simpler:
        cmd.append("--simpler")
    if skip_preflight:
        cmd.append("--skip-preflight")
    if baseline_scored_tsv:
        cmd.extend(["--baseline-scored", baseline_scored_tsv])

    result = _run(cmd, f"Experiment: {experiment_tag}")

    if result.returncode == 2:
        print("ERROR: Experiment pipeline error.", file=sys.stderr)
        return False, None

    keep = result.returncode == 0

    # Find the scored TSV (experiment.py writes it to the eval artifacts directory by default)
    out_dir = DEFAULT_EVAL_OUTPUT_DIR
    scored_tsv = _find_latest_scored(out_dir, experiment_tag)

    return keep, scored_tsv


def _find_latest_scored(directory: str, tag: str) -> str | None:
    """Find the most recent scored_<tag>_*.tsv file in a directory."""
    candidates = []
    for entry in os.listdir(directory):
        if entry.startswith(f"scored_{tag}_") and entry.endswith(".tsv"):
            candidates.append(os.path.join(directory, entry))
    if not candidates:
        return None
    # Most recent by modification time
    return max(candidates, key=os.path.getmtime)


def apply_verdict(keep: bool, experiment_tag: str, iteration_num: int, description: str) -> None:
    """Apply the experiment verdict: commit on KEEP, revert on DISCARD."""
    _banner(f"VERDICT: {'KEEP' if keep else 'DISCARD'}  (iteration {iteration_num})")

    if keep:
        commit_msg = f"{experiment_tag} (iteration {iteration_num}): {description} -- KEEP"
        print(f"  Committing changes: {commit_msg}")
        result = subprocess.run(["git", "add", "-A"], cwd=PROJECT_ROOT)
        if result.returncode != 0:
            print(f"  ERROR: git add failed (exit {result.returncode})", file=sys.stderr)
            return
        result = subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=PROJECT_ROOT,
        )
        if result.returncode != 0:
            print(f"  ERROR: git commit failed (exit {result.returncode})", file=sys.stderr)
            return
        print("  Changes committed.")
    else:
        print("  Reverting working tree changes...")
        result = subprocess.run(["git", "checkout", "--", "."], cwd=PROJECT_ROOT)
        if result.returncode != 0:
            print(f"  ERROR: git checkout failed (exit {result.returncode})", file=sys.stderr)
            return
        print("  Changes reverted.")


def _invoke_autonomous_agent(proposal_path: str) -> None:
    """Invoke the Claude Code CLI with the proposal as a structured prompt."""
    _banner("INVOKING META-AGENT (autonomous mode)")

    with open(proposal_path, encoding="utf-8") as f:
        proposal_content = f.read()

    prompt = textwrap.dedent(f"""\
    You are the AgentFlow meta-improvement agent. Your task is to make exactly ONE
    logical change to improve agent quality scores based on the analysis below.

    RULES:
    - Only modify files listed in the Editable Surface section.
    - Do NOT modify files in the Fixed Boundary (framework/agents/agent.py, framework/database/,
      framework/decorators/, framework/llm/, app/endpoints/, tests/, scripts/eval/).
    - Make the smallest change that addresses the dominant failure pattern.
    - Do not add task-specific prompt hacks or keyword-stuff scoring dimensions.
    - Use absolute imports only. Line length 120 (ruff format).

    EDITABLE FILE TYPES (pick ONE lever per iteration):
    1. Prompt blocks: framework/prompts/blocks/**/*.py (content of prompt strings)
    2. Prompt registry: framework/prompts/registry.py (which blocks go to which agents)
    3. Agent decorators: agents/*.py (enable_reflection, enable_planning, llm_config, description)
    4. Tool metadata: tools/**/*.py — ONLY the @tool() decorator kwargs:
       - description= (what the LLM sees to decide when to call the tool)
       - agent= (which agent(s) have access to the tool)
       - label= (display name)
       Do NOT modify tool function bodies, parameters, or implementation logic.

    PROPOSAL:
    {proposal_content}

    After making your changes, briefly describe what you changed and why.
    """)

    claude_cmd = shutil.which("claude")
    if not claude_cmd:
        print("ERROR: 'claude' CLI not found on PATH. Cannot run autonomous mode.", file=sys.stderr)
        print("  Install Claude Code or switch to interactive mode.", file=sys.stderr)
        return

    cmd = [
        claude_cmd,
        "-p",
        prompt,
        "--allowedTools",
        "Edit,Read,Glob,Grep,Bash",
        "--max-turns",
        "20",
    ]

    print("  Invoking: claude -p '<prompt>' --allowedTools Edit,Read,Glob,Grep,Bash --max-turns 20")
    subprocess.run(cmd, cwd=PROJECT_ROOT)
    print("  Meta-agent invocation complete.")


def _wait_for_interactive_input(proposal_path: str) -> bool:
    """Print the proposal and wait for the user to signal readiness.

    Returns True if the user wants to continue, False to abort.
    """
    _banner("INTERACTIVE MODE — PROPOSAL READY")
    print(f"\n  Proposal file: {proposal_path}")
    print("\n  Review the proposal, make changes to the codebase, then return here.")
    print("  Options:")
    print("    [enter]  — continue to experiment (evaluate changes)")
    print("    s        — skip this iteration")
    print("    q        — quit the meta-loop")

    try:
        response = input("\n  > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n  Received interrupt. Exiting.")
        return False

    if response == "q":
        return False
    if response == "s":
        print("  Skipping iteration.")
        return False
    return True


def _preflight_checks(dataset: str) -> bool:
    """Verify that required files and tools exist before starting."""
    errors = []

    try:
        dataset_id = normalize_dataset_id(dataset)
        list_remote_scenarios(dataset_id)
    except ValueError as exc:
        errors.append(str(exc))

    if not os.path.exists(PROGRAM_MD):
        errors.append(f"Meta program not found: {PROGRAM_MD}")

    # Check that eval scripts are importable
    for module in ["scripts.eval.run", "scripts.eval.judge", "scripts.eval.report", "scripts.eval.trajectory"]:
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            errors.append(f"Cannot import {module}: {result.stderr.strip()[:200]}")

    if errors:
        _banner("PREFLIGHT FAILED")
        for e in errors:
            print(f"  - {e}")
        return False

    _banner("PREFLIGHT OK")
    return True


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main_loop(args: argparse.Namespace) -> int:
    """Orchestrate the autonomous meta-improvement loop.

    Returns 0 on clean exit, 1 on error.
    """
    _banner("AGENTFLOW META-IMPROVEMENT LOOP", char="*")
    print(f"  Dataset:       {args.dataset}")
    print(f"  Autonomous:    {args.autonomous}")
    print(f"  Max iters:     {args.max_iterations or 'unlimited'}")
    print(f"  Quality gate:  {args.quality_gate}")
    print(f"  Agent:         {args.agent_name}")
    print(f"  Baseline tag:  {args.baseline_tag}")

    # Preflight
    if not args.skip_preflight and not _preflight_checks(args.dataset):
        return 1

    # Load program.md
    program_md = _load_program_md()

    # Load or initialize state
    state = _load_state()
    iteration = state["current_iteration"]
    consecutive_discards = 0

    # Count trailing discards from history
    for entry in reversed(state.get("history", [])):
        if entry.get("verdict") == "DISCARD":
            consecutive_discards += 1
        else:
            break

    # -----------------------------------------------------------------------
    # Step 1: Establish baseline (if not provided)
    # -----------------------------------------------------------------------
    if args.baseline_results and os.path.exists(args.baseline_results):
        baseline_scored_tsv = args.baseline_results
        baseline_tag = args.baseline_tag
        print(f"\n  Using existing baseline: {baseline_scored_tsv}")
    elif state.get("baseline_scored_tsv") and os.path.exists(state["baseline_scored_tsv"]):
        baseline_scored_tsv = state["baseline_scored_tsv"]
        baseline_tag = state.get("baseline_tag", args.baseline_tag)
        print(f"\n  Resuming with baseline from state: {baseline_scored_tsv}")
    else:
        baseline_scored_tsv, exit_code = run_baseline(
            dataset=args.dataset,
            agent_name=args.agent_name,
            base_url=args.base_url,
            baseline_tag=args.baseline_tag,
            quality_gate=args.quality_gate,
            skip_preflight=args.skip_preflight,
        )
        baseline_tag = args.baseline_tag
        if exit_code != 0:
            print("ERROR: Could not establish baseline. Aborting.", file=sys.stderr)
            return 1

    # Persist baseline into state
    state["baseline_tag"] = baseline_tag
    state["baseline_scored_tsv"] = baseline_scored_tsv
    _save_state(state)

    # -----------------------------------------------------------------------
    # Main iteration loop
    # -----------------------------------------------------------------------
    while True:
        iteration += 1

        # Check max iterations
        if args.max_iterations and iteration > args.max_iterations:
            _banner(f"MAX ITERATIONS REACHED ({args.max_iterations})")
            break

        _banner(f"ITERATION {iteration}", char="=")
        print(f"  Consecutive discards: {consecutive_discards}")

        # Step 2: Diagnose failures
        failures_report = diagnose_failures(
            scored_tsv=baseline_scored_tsv,
            dataset=args.dataset,
            quality_gate=args.quality_gate,
        )

        # If no failures, report success and continue (may still simplify)
        below_gate = failures_report.get("summary", {}).get("below_gate", 0)
        if below_gate == 0:
            _banner("ALL TURNS PASS QUALITY GATE")
            print("  No failures to fix. Consider simplification or expanding the dataset.")
            if not args.autonomous:
                try:
                    response = input("  Continue? [enter=yes, q=quit]: ").strip().lower()
                    if response == "q":
                        break
                except (EOFError, KeyboardInterrupt):
                    break

        # Step 3: Generate proposal
        proposal_path = generate_proposal(
            failures_report=failures_report,
            program_md=program_md,
            iteration_num=iteration,
            consecutive_discards=consecutive_discards,
        )

        # Step 4: Act on proposal
        if args.autonomous:
            _invoke_autonomous_agent(proposal_path)
        else:
            should_continue = _wait_for_interactive_input(proposal_path)
            if not should_continue:
                # Check if user wants to quit entirely or just skip
                # _wait_for_interactive_input already handles 'q' vs 's'
                # If we get False, check if it was a skip (iteration continues)
                # or quit (loop breaks). We break here; skip is handled internally.
                break

        # Step 5: Run experiment
        experiment_tag = f"iter_{iteration}"
        description = f"Iteration {iteration} improvement"

        keep, scored_tsv = run_experiment(
            dataset=args.dataset,
            baseline_tag=baseline_tag,
            experiment_tag=experiment_tag,
            description=description,
            simpler=False,
            quality_gate=args.quality_gate,
            agent_name=args.agent_name,
            base_url=args.base_url,
            skip_preflight=True,  # Already verified at startup
            baseline_scored_tsv=baseline_scored_tsv,
        )

        # Step 6: Apply verdict
        history_entry = {
            "iteration": iteration,
            "experiment_tag": experiment_tag,
            "verdict": "KEEP" if keep else "DISCARD",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "scored_tsv": scored_tsv,
            "consecutive_discards": consecutive_discards,
        }

        if scored_tsv is None:
            # Pipeline error — treat as discard but don't revert (nothing changed by pipeline)
            print("  Pipeline error. Treating as DISCARD.")
            keep = False
            history_entry["verdict"] = "ERROR"

        apply_verdict(
            keep=keep,
            experiment_tag=experiment_tag,
            iteration_num=iteration,
            description=description,
        )

        if keep:
            consecutive_discards = 0
            # Update baseline to the new scored results
            if scored_tsv:
                baseline_scored_tsv = scored_tsv
                baseline_tag = experiment_tag
            print(f"  New baseline: {baseline_scored_tsv}")
        else:
            consecutive_discards += 1
            if consecutive_discards >= MAX_CONSECUTIVE_DISCARDS:
                _banner(f"WARNING: {consecutive_discards} CONSECUTIVE DISCARDS")
                print("  The current approach axis is not working.")
                print("  Next iteration will suggest a different strategy.")

        # Update state
        state["current_iteration"] = iteration
        state["baseline_tag"] = baseline_tag
        state["baseline_scored_tsv"] = baseline_scored_tsv
        state.setdefault("history", []).append(history_entry)
        _save_state(state)

        print(f"\n  Iteration {iteration} complete: {'KEEP' if keep else 'DISCARD'}")

    # -----------------------------------------------------------------------
    # Final summary
    # -----------------------------------------------------------------------
    _banner("META-LOOP SUMMARY", char="*")
    history = state.get("history", [])
    total_iterations = iteration - (history[0].get("iteration", 1) - 1) if history else 0
    keeps = sum(1 for h in state.get("history", []) if h.get("verdict") == "KEEP")
    discards = sum(1 for h in state.get("history", []) if h.get("verdict") in ("DISCARD", "ERROR"))
    print(f"  Iterations run: {total_iterations}")
    print(f"  KEEP:           {keeps}")
    print(f"  DISCARD/ERROR:  {discards}")
    print(f"  Final baseline: {baseline_scored_tsv}")
    print(f"  State file:     {STATE_FILE}")

    return 0


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Autonomous meta-improvement loop for AgentFlow agents",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              # Interactive mode:
              uv run python -m scripts.meta_loop --dataset meta_benchmark

              # Autonomous with claude-code:
              uv run python -m scripts.meta_loop \\
                  --dataset meta_benchmark \\
                  --autonomous --max-iterations 10

              # Resume from existing baseline:
              uv run python -m scripts.meta_loop \\
                  --dataset meta_benchmark \\
                  --baseline-results tmp/evals/scored_baseline.tsv
        """),
    )
    parser.add_argument("--dataset", required=True, help="Remote eval dataset id from the CF dashboard")
    parser.add_argument(
        "--baseline-results",
        default=None,
        help="Path to existing scored baseline TSV (skip initial baseline run)",
    )
    parser.add_argument("--baseline-tag", default="baseline", help="Tag for the baseline (default: baseline)")
    parser.add_argument("--autonomous", action="store_true", help="Run in autonomous mode (invoke claude-code CLI)")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Max iterations before stopping (default: unlimited)",
    )
    parser.add_argument("--quality-gate", type=float, default=0.6, help="Minimum quality score (default: 0.6)")
    parser.add_argument("--base-url", default=None, help="AgentFlow server URL")
    parser.add_argument("--agent-name", default="MainAgent", help="Agent name (default: MainAgent)")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip dependency checks")
    args = parser.parse_args()

    return main_loop(args)


if __name__ == "__main__":
    sys.exit(main())
