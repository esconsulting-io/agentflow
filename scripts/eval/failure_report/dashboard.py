"""Read eval results from the local Wrangler D1/R2 dashboard store."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from scripts.eval.failure_report.models import ModelResult, ScenarioReport, TraceSummary
from scripts.eval.failure_report.trace_reader import TraceReader


@dataclass(frozen=True)
class DashboardPaths:
    d1_db: Path
    r2_db: Path
    r2_blobs: Path


def _sqlite_db_sort_key(path: Path) -> tuple[int, float, str]:
    stat = path.stat()
    return (-stat.st_size, -stat.st_mtime, path.name)


def find_dashboard_paths(evals_root: Path) -> DashboardPaths:
    """Locate local miniflare D1 and R2 paths under agentflow-evals/."""
    wrangler = evals_root / ".wrangler" / "state" / "v3"
    d1_dir = wrangler / "d1" / "miniflare-D1DatabaseObject"
    r2_dir = wrangler / "r2" / "miniflare-R2BucketObject"
    blobs_dir = wrangler / "r2" / "agentflow-evals-traces" / "blobs"

    d1_files = sorted(
        (path for path in d1_dir.glob("*.sqlite") if path.name != "metadata.sqlite"),
        key=_sqlite_db_sort_key,
    )
    if not d1_files:
        raise FileNotFoundError(f"No local D1 database found in {d1_dir}")
    d1_db = d1_files[0]

    r2_files = sorted(
        (path for path in r2_dir.glob("*.sqlite") if path.name != "metadata.sqlite"),
        key=_sqlite_db_sort_key,
    )
    if not r2_files:
        raise FileNotFoundError(f"No local R2 bucket database found in {r2_dir}")

    if not blobs_dir.is_dir():
        raise FileNotFoundError(f"R2 blob directory not found: {blobs_dir}")

    return DashboardPaths(d1_db=d1_db, r2_db=r2_files[0], r2_blobs=blobs_dir)


def _base_scenario_id(scenario_id: str) -> str:
    if "__" in scenario_id:
        return scenario_id.rsplit("__", 1)[0]
    return scenario_id


def _prefer_model_result(existing: ModelResult | None, candidate: ModelResult) -> ModelResult:
    """Pick the best result when duplicate scenario variants map to the same base id."""
    if existing is None:
        return candidate
    if candidate.passed != existing.passed:
        return candidate if candidate.passed else existing
    if candidate.trace.trace_available and not existing.trace.trace_available:
        return candidate
    if existing.trace.trace_available and not candidate.trace.trace_available:
        return existing
    return candidate


def parse_run_identifiers(raw: Sequence[str]) -> list[str]:
    """Split comma-separated and repeated --run-ids values, preserving order."""
    identifiers: list[str] = []
    seen: set[str] = set()
    for item in raw:
        for part in str(item).split(","):
            identifier = part.strip()
            if not identifier or identifier in seen:
                continue
            seen.add(identifier)
            identifiers.append(identifier)
    return identifiers


def resolve_runs_by_id_or_tag(
    connection: sqlite3.Connection,
    dataset_id: str,
    identifiers: Sequence[str],
) -> dict[str, dict[str, object]]:
    """Resolve completed runs by primary id or dashboard tag, keyed by model."""
    requested = parse_run_identifiers(identifiers)
    if not requested:
        raise ValueError("At least one run id or tag is required")

    placeholders = ",".join("?" * len(requested))
    rows = connection.execute(
        f"""
        SELECT r.id, r.model, r.tag, r.created_at, COUNT(s.id) AS score_count
        FROM runs r
        JOIN scores s ON s.run_id = r.id
        WHERE r.dataset_id = ?
          AND r.status = 'completed'
          AND (r.id IN ({placeholders}) OR r.tag IN ({placeholders}))
        GROUP BY r.id
        """,
        (dataset_id, *requested, *requested),
    ).fetchall()

    by_id = {str(row["id"]): dict(row) for row in rows}
    by_tag = {str(row["tag"]): dict(row) for row in rows}

    resolved: dict[str, dict[str, object]] = {}
    missing: list[str] = []
    for identifier in requested:
        row = by_id.get(identifier) or by_tag.get(identifier)
        if row is None:
            missing.append(identifier)
            continue
        model = str(row["model"] or "unknown").strip() or "unknown"
        existing = resolved.get(model)
        if existing and str(existing["id"]) != str(row["id"]):
            raise RuntimeError(f"Selected runs {existing['id']!r} and {row['id']!r} both map to model {model!r}")
        resolved[model] = row

    if missing:
        raise RuntimeError(f"Runs not found for dataset {dataset_id!r}: {', '.join(missing)}")
    return resolved


def _parse_tool_calls(raw: object) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return []


class LocalDashboardClient:
    """Query completed runs, scores, and traces from local dashboard storage."""

    def __init__(self, paths: DashboardPaths) -> None:
        self.paths = paths
        self._d1 = sqlite3.connect(paths.d1_db)
        self._d1.row_factory = sqlite3.Row
        self._trace_reader = TraceReader(paths.r2_db, paths.r2_blobs)

    def close(self) -> None:
        self._d1.close()
        self._trace_reader.close()

    def __enter__(self) -> LocalDashboardClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def latest_full_runs(
        self,
        dataset_id: str,
        *,
        exclude_models: set[str] | None = None,
        min_score_rows: int = 100,
    ) -> dict[str, dict[str, object]]:
        """Return the newest completed full run per model."""
        exclude = {model.strip() for model in (exclude_models or set()) if model.strip()}
        rows = self._d1.execute(
            """
            SELECT r.id, r.model, r.tag, r.created_at, COUNT(s.id) AS score_count
            FROM runs r
            JOIN scores s ON s.run_id = r.id
            WHERE r.dataset_id = ? AND r.status = 'completed'
            GROUP BY r.id
            HAVING score_count >= ?
            ORDER BY r.created_at DESC
            """,
            (dataset_id, min_score_rows),
        ).fetchall()

        latest: dict[str, dict[str, object]] = {}
        for row in rows:
            model = (row["model"] or "unknown").strip()
            if model in exclude or model in latest:
                continue
            latest[model] = dict(row)
        return latest

    def selected_runs(
        self,
        dataset_id: str,
        *,
        run_ids: Sequence[str] | None = None,
        exclude_models: set[str] | None = None,
        min_score_rows: int = 100,
    ) -> dict[str, dict[str, object]]:
        """Return explicit run ids/tags, or the newest full run per model."""
        if run_ids:
            selected = resolve_runs_by_id_or_tag(self._d1, dataset_id, run_ids)
            exclude = {model.strip() for model in (exclude_models or set()) if model.strip()}
            return {model: row for model, row in selected.items() if model not in exclude}
        return self.latest_full_runs(
            dataset_id,
            exclude_models=exclude_models,
            min_score_rows=min_score_rows,
        )

    def scenario_catalog(self, dataset_id: str) -> dict[str, dict[str, object]]:
        """Return prompt/reference metadata keyed by scenario id."""
        catalog: dict[str, dict[str, object]] = {}
        for row in self._d1.execute(
            """
            SELECT s.id, s.tags, t.user_message, t.reference_response, t.reference_tool_calls
            FROM scenarios s
            JOIN scenario_datasets sd ON sd.scenario_id = s.id
            JOIN turns t ON t.scenario_id = s.id AND t.turn_index = 0
            WHERE sd.dataset_id = ?
            ORDER BY s.id
            """,
            (dataset_id,),
        ):
            catalog[row["id"]] = {
                "tags": json.loads(row["tags"] or "[]"),
                "user_message": row["user_message"] or "",
                "reference_response": row["reference_response"] or "",
                "reference_tool_calls": _parse_tool_calls(row["reference_tool_calls"]),
            }
        return catalog

    def build_scenario_reports(
        self,
        dataset_id: str,
        *,
        exclude_models: set[str] | None = None,
        min_runs: int = 1,
        run_ids: Sequence[str] | None = None,
        selected_runs: dict[str, dict[str, object]] | None = None,
    ) -> list[ScenarioReport]:
        latest_runs = selected_runs or self.selected_runs(
            dataset_id,
            run_ids=run_ids,
            exclude_models=exclude_models,
        )
        if not latest_runs:
            raise RuntimeError(f"No completed full runs found for dataset {dataset_id!r}")

        catalog = self.scenario_catalog(dataset_id)
        models = sorted(latest_runs)
        run_id_by_model = {model: str(latest_runs[model]["id"]) for model in models}

        scenario_results: dict[str, dict[str, ModelResult]] = {sid: {} for sid in catalog}

        for model in models:
            run_id = run_id_by_model[model]
            score_rows = self._d1.execute(
                """
                SELECT scenario_id, passed, primary_failure, reasoning,
                       actual_tool_calls, actual_response
                FROM scores
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchall()

            trace_rows = self._d1.execute(
                """
                SELECT scenario_id, turn_index, r2_key, step_count, duration_ms, status
                FROM traces
                WHERE run_id = ? AND status = 'ready'
                """,
                (run_id,),
            ).fetchall()
            trace_by_scenario = {(row["scenario_id"], row["turn_index"]): dict(row) for row in trace_rows}

            for score in score_rows:
                base_id = _base_scenario_id(score["scenario_id"])
                if base_id not in catalog:
                    continue

                trace_meta = trace_by_scenario.get((score["scenario_id"], 0))
                trace_summary = TraceSummary()
                if trace_meta and trace_meta.get("r2_key"):
                    trace_summary = self._trace_reader.summarize(trace_meta["r2_key"])
                    if trace_meta.get("step_count") is not None:
                        trace_summary.step_count = int(trace_meta["step_count"])
                    if trace_meta.get("duration_ms") is not None:
                        trace_summary.duration_ms = int(trace_meta["duration_ms"])

                passed = bool(score["passed"])
                result = ModelResult(
                    model=model,
                    run_id=run_id,
                    passed=passed,
                    primary_failure=(score["primary_failure"] or "").strip(),
                    reasoning=(score["reasoning"] or "").strip(),
                    actual_tool_calls=_parse_tool_calls(score["actual_tool_calls"]),
                    actual_response=(score["actual_response"] or "").strip(),
                    trace=trace_summary,
                )

                existing = scenario_results[base_id].get(model)
                scenario_results[base_id][model] = _prefer_model_result(existing, result)

        reports: list[ScenarioReport] = []
        for scenario_id, meta in catalog.items():
            results_by_model = scenario_results.get(scenario_id, {})
            model_results = [results_by_model[model] for model in models if model in results_by_model]
            if len(model_results) < min_runs:
                continue

            pass_count = sum(1 for result in model_results if result.passed)
            if pass_count >= len(model_results):
                continue

            passing = [result.model for result in model_results if result.passed]
            failing = [result.model for result in model_results if not result.passed]
            reports.append(
                ScenarioReport(
                    scenario_id=scenario_id,
                    user_message=str(meta["user_message"]),
                    reference_response=str(meta["reference_response"]),
                    reference_tool_calls=list(meta["reference_tool_calls"]),
                    tags=list(meta["tags"]),
                    pass_count=pass_count,
                    total_models=len(model_results),
                    passing_models=passing,
                    failing_models=failing,
                    model_results=model_results,
                )
            )

        reports.sort(key=lambda report: (report.pass_rate, report.scenario_id))
        return reports
