"""Full meta-improvement loop: run -> judge -> report in a single command.

Orchestrates the eval pipeline end-to-end. Exits 0 for KEEP, 1 for DISCARD
so CI or a meta-agent can act on the result.

Usage:
    python -m scripts.eval.experiment \
        --dataset eval_datasets/core_workflows.json \
        --baseline-tag baseline \
        --experiment-tag prompt_v2 \
        --description "Simplified MainAgent system prompt"

    # With --simpler flag to keep when complexity is reduced at same quality:
    python -m scripts.eval.experiment \
        --dataset eval_datasets/core_workflows.json \
        --baseline-tag baseline \
        --experiment-tag prompt_v2 \
        --simpler \
        --description "Removed redundant chain-of-thought preamble"
"""

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone


def _run_step(label: str, cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
    """Run a subprocess step, printing its output in real time."""
    separator = "-" * 60
    print(f"\n{separator}")
    print(f"  STEP: {label}")
    print(f"  CMD:  {' '.join(cmd)}")
    print(separator)

    start = time.perf_counter()
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=False,
        text=True,
    )
    elapsed = time.perf_counter() - start
    status = "OK" if result.returncode == 0 else f"FAIL (exit {result.returncode})"
    print(f"  [{status}] {label} completed in {elapsed:.1f}s")
    return result


def _resolve_git_commit(cwd: str) -> str:
    """Get the short git commit hash, or 'unknown' if not in a repo."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def main() -> int:
    """Run the full experiment loop and return the exit code (0=KEEP, 1=DISCARD)."""
    parser = argparse.ArgumentParser(
        description="Run full eval experiment: run -> judge -> report",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0  KEEP    — experiment is an improvement\n"
            "  1  DISCARD — experiment did not improve (or regressed)\n"
            "  2  ERROR   — pipeline failure (run/judge crashed)\n"
        ),
    )
    parser.add_argument("--dataset", required=True, help="Path to eval dataset JSON")
    parser.add_argument(
        "--baseline-tag", required=True, help="Tag for the baseline run (must already exist in results)"
    )
    parser.add_argument("--experiment-tag", required=True, help="Tag for the experiment run")
    parser.add_argument("--description", default="", help="Human-readable description of the experiment")
    parser.add_argument("--simpler", action="store_true", help="Indicate the change reduces complexity (favors KEEP)")
    parser.add_argument("--quality-gate", type=float, default=0.6, help="Minimum quality score to pass (default 0.6)")
    parser.add_argument("--judge-model", default=None, help="Override judge model (default from EVAL_JUDGE_MODEL)")
    parser.add_argument("--model", default=None, help="Model override for the eval run")
    parser.add_argument("--base-url", default=None, help="AgentFlow server URL override")
    parser.add_argument("--agent-id", default=None, help="Agent ID override")
    parser.add_argument("--agent-name", default="MainAgent", help="Agent name (resolved if --agent-id not set)")
    parser.add_argument("--auth-mode", choices=["user", "m2m"], default="user", help="Auth mode for eval runner")
    parser.add_argument("--auth-token", default=None, help="User bearer token for --auth-mode user")
    parser.add_argument("--m2m-tenant", default=None, help="Tenant header value for m2m mode")
    parser.add_argument("--m2m-user-id", default=None, help="User ID header value for m2m mode")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip dependency checks before running")
    parser.add_argument("--output-dir", default=None, help="Directory for results (default: same dir as dataset)")
    parser.add_argument(
        "--baseline-scored", default=None, help="Path to existing scored baseline TSV to merge for comparison"
    )
    parser.add_argument(
        "--history", default="eval_datasets/history.tsv", help="Path to history.tsv for experiment tracking"
    )
    args = parser.parse_args()

    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    commit = _resolve_git_commit(project_root)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    # Derive output paths
    output_dir = args.output_dir or os.path.dirname(os.path.abspath(args.dataset))
    os.makedirs(output_dir, exist_ok=True)

    results_tsv = os.path.join(output_dir, f"results_{args.experiment_tag}_{timestamp}.tsv")
    scored_tsv = os.path.join(output_dir, f"scored_{args.experiment_tag}_{timestamp}.tsv")

    print("=" * 60)
    print("  EXPERIMENT")
    print("=" * 60)
    print(f"  Dataset:        {args.dataset}")
    print(f"  Baseline tag:   {args.baseline_tag}")
    print(f"  Experiment tag: {args.experiment_tag}")
    print(f"  Description:    {args.description or '(none)'}")
    print(f"  Simpler:        {args.simpler}")
    print(f"  Quality gate:   {args.quality_gate}")
    print(f"  Commit:         {commit}")
    print(f"  Results:        {results_tsv}")
    print(f"  Scored:         {scored_tsv}")
    print("=" * 60)

    overall_start = time.perf_counter()

    # -----------------------------------------------------------------------
    # Step 1: Run eval with the experiment tag
    # -----------------------------------------------------------------------
    run_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.run",
        "--dataset",
        args.dataset,
        "--tag",
        args.experiment_tag,
        "--output",
        results_tsv,
    ]
    if args.model:
        run_cmd.extend(["--model", args.model])
    if args.base_url:
        run_cmd.extend(["--base-url", args.base_url])
    if args.agent_id:
        run_cmd.extend(["--agent-id", args.agent_id])
    if args.agent_name:
        run_cmd.extend(["--agent-name", args.agent_name])
    run_cmd.extend(["--auth-mode", args.auth_mode])
    if args.auth_token:
        run_cmd.extend(["--auth-token", args.auth_token])
    if args.m2m_tenant:
        run_cmd.extend(["--m2m-tenant", args.m2m_tenant])
    if args.m2m_user_id:
        run_cmd.extend(["--m2m-user-id", args.m2m_user_id])
    if args.skip_preflight:
        run_cmd.append("--skip-preflight")

    result = _run_step("Eval Run", run_cmd, project_root)
    if result.returncode != 0:
        print("\nERROR: Eval run failed. Aborting experiment.")
        return 2

    # -----------------------------------------------------------------------
    # Step 2: Score with the LLM judge
    # -----------------------------------------------------------------------
    judge_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.judge",
        "--dataset",
        args.dataset,
        "--results",
        results_tsv,
        "--output",
        scored_tsv,
    ]
    if args.judge_model:
        judge_cmd.extend(["--judge-model", args.judge_model])

    result = _run_step("LLM Judge", judge_cmd, project_root)
    if result.returncode != 0:
        print("\nERROR: Judge scoring failed. Aborting experiment.")
        return 2

    # -----------------------------------------------------------------------
    # Step 2.5a: Upload scored results to evals dashboard
    # -----------------------------------------------------------------------
    dataset_id = os.path.splitext(os.path.basename(args.dataset))[0]
    upload_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.upload",
        "--scored",
        scored_tsv,
        "--dataset-id",
        dataset_id,
        "--tag",
        args.experiment_tag,
        "--commit",
        commit,
    ]
    _run_step("Upload to Dashboard", upload_cmd, project_root)
    # Non-blocking: upload failure doesn't abort the experiment

    # -----------------------------------------------------------------------
    # Step 2.5b: Merge baseline scored data if provided
    # -----------------------------------------------------------------------
    merged_tsv = scored_tsv
    if args.baseline_scored and os.path.exists(args.baseline_scored):
        merged_tsv = scored_tsv.replace(".tsv", "_merged.tsv")
        with open(args.baseline_scored, encoding="utf-8") as bf:
            baseline_lines = bf.readlines()
        with open(scored_tsv, encoding="utf-8") as ef:
            experiment_lines = ef.readlines()
        with open(merged_tsv, "w", encoding="utf-8") as mf:
            # Write header from experiment file
            mf.write(experiment_lines[0])
            # Write baseline data rows
            for line in baseline_lines[1:]:
                mf.write(line)
            # Write experiment data rows
            for line in experiment_lines[1:]:
                mf.write(line)
        print(f"\n  Merged baseline + experiment into {merged_tsv}")

    # -----------------------------------------------------------------------
    # Step 3: Report with comparison + history append
    # -----------------------------------------------------------------------
    report_cmd = [
        sys.executable,
        "-m",
        "scripts.eval.report",
        "--results",
        merged_tsv,
        "--compare",
        args.baseline_tag,
        args.experiment_tag,
        "--quality-gate",
        str(args.quality_gate),
        "--history",
        args.history,
        "--commit",
        commit,
        "--description",
        args.description or args.experiment_tag,
    ]
    if args.simpler:
        report_cmd.append("--simpler")

    result = _run_step("Report + Verdict", report_cmd, project_root)

    # Report exits 0 for KEEP, 1 for DISCARD
    keep = result.returncode == 0
    total_time = time.perf_counter() - overall_start

    # -----------------------------------------------------------------------
    # Summary
    # -----------------------------------------------------------------------
    print("\n" + "=" * 60)
    print("  EXPERIMENT COMPLETE")
    print("=" * 60)
    print(f"  Verdict:    {'KEEP' if keep else 'DISCARD'}")
    print(f"  Total time: {total_time:.1f}s")
    print(f"  Results:    {results_tsv}")
    print(f"  Scored:     {scored_tsv}")
    print(f"  History:    {args.history}")
    print("=" * 60)

    return 0 if keep else 1


if __name__ == "__main__":
    sys.exit(main())
