"""CLI for generating reproducible eval failure analysis PDFs.

Usage:
    uv run python -m scripts.eval.failure_report \\
        --dataset core_100 \\
        --evals-root ../agentflow-evals

Re-run after new eval results — summaries are cached under the output directory.
Use --refresh-summaries to re-call GPT-5.4, or --pdf-only to rebuild the PDF from cache.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from scripts.eval.failure_report.dashboard import (
    LocalDashboardClient,
    find_dashboard_paths,
    parse_run_identifiers,
)
from scripts.eval.failure_report.models import ExecutiveSummary, ScenarioReport
from scripts.eval.failure_report.pdf_builder import FailureReportPdfBuilder
from scripts.eval.failure_report.summarizer import DEFAULT_SUMMARY_MODEL, FailureReportSummarizer

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EVALS_ROOT = PROJECT_ROOT.parent / "agentflow-evals"
DEFAULT_OUTPUT_DIR = DEFAULT_EVALS_ROOT / "reports"


def _load_json(path: Path) -> dict | list | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _reports_from_cache(raw: list[dict]) -> list[ScenarioReport]:
    reports: list[ScenarioReport] = []
    for item in raw:
        reports.append(
            ScenarioReport(
                scenario_id=item["scenario_id"],
                user_message=item["user_message"],
                reference_response=item["reference_response"],
                reference_tool_calls=item.get("reference_tool_calls") or [],
                tags=item.get("tags") or [],
                pass_count=int(item["pass_count"]),
                total_models=int(item["total_models"]),
                passing_models=item.get("passing_models") or [],
                failing_models=item.get("failing_models") or [],
                model_results=[],
                issue_summary=item.get("issue_summary") or "",
                llm_analysis=item.get("llm_analysis") or {},
            )
        )
    return reports


def _executive_from_cache(raw: dict) -> ExecutiveSummary:
    return ExecutiveSummary(
        paragraphs=list(raw.get("paragraphs") or []),
        representative_links=list(raw.get("representative_links") or []),
    )


async def _run(args: argparse.Namespace) -> int:
    evals_root = Path(args.evals_root).resolve()
    output_dir = Path(args.output_dir).resolve()
    cache_dir = output_dir / args.dataset / "cache"
    pdf_path = output_dir / args.dataset / args.pdf_name

    snapshot_path = cache_dir / "dataset_snapshot.json"
    summaries_path = cache_dir / "scenario_summaries.json"
    executive_path = cache_dir / "executive_summary.json"

    if args.pdf_only:
        summaries_raw = _load_json(summaries_path)
        executive_raw = _load_json(executive_path)
        snapshot_raw = _load_json(snapshot_path)
        if not isinstance(summaries_raw, list):
            print("ERROR: Missing cached summaries. Run without --pdf-only first.", file=sys.stderr)
            return 1

        reports = _reports_from_cache(summaries_raw)
        models = list(snapshot_raw.get("models") or []) if isinstance(snapshot_raw, dict) else []

        if args.refresh_executive:
            summarizer = FailureReportSummarizer(model=args.summary_model, concurrency=args.concurrency)
            print("Generating executive summary...")
            executive = await summarizer.summarize_executive(reports, dataset_id=args.dataset, models=models)
            _write_json(executive_path, executive.to_dict())
            print(f"Cached executive summary to {executive_path}")
        elif isinstance(executive_raw, dict):
            executive = _executive_from_cache(executive_raw)
        else:
            print("ERROR: Missing cached executive summary.", file=sys.stderr)
            return 1

        FailureReportPdfBuilder(pdf_path).build(
            dataset_id=args.dataset,
            models=models,
            executive=executive,
            reports=reports,
        )
        print(f"PDF written to {pdf_path}")
        return 0

    paths = find_dashboard_paths(evals_root)
    exclude_models = {item.strip() for item in args.exclude_models.split(",") if item.strip()}
    run_ids = parse_run_identifiers(args.run_ids)

    with LocalDashboardClient(paths) as dashboard:
        selected_runs = dashboard.selected_runs(
            args.dataset,
            run_ids=run_ids or None,
            exclude_models=exclude_models,
        )
        reports = dashboard.build_scenario_reports(
            args.dataset,
            exclude_models=exclude_models,
            min_runs=args.min_runs,
            selected_runs=selected_runs,
        )
        models = sorted(selected_runs)

    if not reports:
        print(f"No scenarios below 100% pass rate for dataset {args.dataset!r} with at least {args.min_runs} runs.")
        return 0

    print(f"Loaded {len(reports)} scenarios below 100% pass ({len(models)} models, min_runs={args.min_runs})")
    if run_ids:
        print(f"Pinned to {len(selected_runs)} selected run(s)")

    _write_json(
        snapshot_path,
        {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dataset_id": args.dataset,
            "models": models,
            "run_ids": [str(selected_runs[model]["id"]) for model in models],
            "run_tags": [str(selected_runs[model].get("tag") or "") for model in models],
            "scenario_count": len(reports),
            "exclude_models": sorted(exclude_models),
            "min_runs": args.min_runs,
        },
    )

    summarizer = FailureReportSummarizer(model=args.summary_model, concurrency=args.concurrency)

    if args.refresh_summaries or not summaries_path.exists():
        print(f"Summarizing {len(reports)} scenarios with {args.summary_model} (concurrency={args.concurrency})...")
        reports = await summarizer.summarize_scenarios(reports)
        _write_json(summaries_path, [report.to_dict() for report in reports])
        print(f"Cached scenario summaries to {summaries_path}")
    else:
        cached = _load_json(summaries_path)
        if isinstance(cached, list):
            cached_by_id = {item["scenario_id"]: item for item in cached if isinstance(item, dict)}
            for report in reports:
                cached_item = cached_by_id.get(report.scenario_id)
                if cached_item:
                    report.issue_summary = cached_item.get("issue_summary") or ""
                    report.llm_analysis = cached_item.get("llm_analysis") or {}
            print(f"Loaded cached scenario summaries from {summaries_path}")

    if args.refresh_executive or not executive_path.exists():
        print("Generating executive summary...")
        executive = await summarizer.summarize_executive(reports, dataset_id=args.dataset, models=models)
        _write_json(executive_path, executive.to_dict())
        print(f"Cached executive summary to {executive_path}")
    else:
        executive_raw = _load_json(executive_path)
        executive = _executive_from_cache(executive_raw if isinstance(executive_raw, dict) else {})
        print(f"Loaded cached executive summary from {executive_path}")

    # Use cached summaries for PDF text (includes issue_summary even if model_results stripped)
    summaries_for_pdf = _load_json(summaries_path)
    pdf_reports = _reports_from_cache(summaries_for_pdf if isinstance(summaries_for_pdf, list) else [])

    FailureReportPdfBuilder(pdf_path).build(
        dataset_id=args.dataset,
        models=models,
        executive=executive,
        reports=pdf_reports,
    )
    print(f"PDF written to {pdf_path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate eval failure analysis PDF from local dashboard data")
    parser.add_argument("--dataset", default="core_100", help="Dataset id (default: core_100)")
    parser.add_argument(
        "--evals-root",
        default=str(DEFAULT_EVALS_ROOT),
        help="Path to agentflow-evals checkout with local .wrangler state",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Directory for PDF output and cache (default: agentflow-evals/reports)",
    )
    parser.add_argument(
        "--pdf-name",
        default="failure_analysis.pdf",
        help="PDF filename inside <output-dir>/<dataset>/",
    )
    parser.add_argument(
        "--run-ids",
        action="append",
        default=[],
        help="Run id or dashboard tag to include (repeatable or comma-separated). Default: latest full run per model.",
    )
    parser.add_argument(
        "--exclude-models",
        default="openai/gpt-5.5-pro",
        help="Comma-separated model ids to exclude (default: openai/gpt-5.5-pro)",
    )
    parser.add_argument(
        "--summary-model",
        default=DEFAULT_SUMMARY_MODEL,
        help="LLM for scenario and executive summaries (default: openai/gpt-5.4)",
    )
    parser.add_argument("--concurrency", type=int, default=8, help="Parallel LLM requests (default: 8)")
    parser.add_argument(
        "--min-runs",
        type=int,
        default=1,
        help="Minimum model runs required to include a scenario (default: 1)",
    )
    parser.add_argument(
        "--refresh-summaries",
        action="store_true",
        help="Re-run GPT scenario summaries even if cache exists",
    )
    parser.add_argument(
        "--refresh-executive",
        action="store_true",
        help="Re-run GPT executive summary even if cache exists",
    )
    parser.add_argument(
        "--pdf-only",
        action="store_true",
        help="Rebuild PDF from cached summaries without re-querying dashboard or LLM",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
