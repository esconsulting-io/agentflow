"""Local eval runner daemon for the AgentFlow Evals dashboard.

Polls the eval dashboard for pending jobs, executes run once, then judge +
upload per selected judge (each upload is its own dashboard run sharing
replay_id). Reports progress back. Also ticks due schedules so recurring
evals enqueue automatically.

Usage:
    # Terminal 1: dashboard + D1
    cd agentflow-evals && npm run dev:worker

    # Terminal 2: AgentFlow API
    cd agentflow && make dev-db

    # Terminal 3: runner
    cd agentflow
    EVALS_DASHBOARD_URL=http://localhost:8787/api \\
    EVALS_API_TOKEN=local-dev-token \\
    uv run python -m scripts.eval.local_runner

GitHub Actions (hosted dashboard) drains the queue against a live tenant:

    EVAL_RUNNER_FORCE_BASE_URL=$EVAL_BASE_URL \\
    uv run python -m scripts.eval.local_runner --until-idle
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import contextlib
from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any

# Capture shell env before scripts.eval.utils load_dotenv(override=True) runs on import.
_SHELL_DASHBOARD_URL = os.environ.get("EVALS_DASHBOARD_URL")

import httpx  # noqa: E402

from scripts.eval.utils import (  # noqa: E402
    PROJECT_ROOT,
    build_dashboard_headers,
    dashboard_api_base,
    dashboard_scenario_id,
    default_eval_artifact_dir,
    load_eval_scenarios,
    load_local_eval_scenarios,
)

DEFAULT_POLL_SECONDS = 5.0
DEFAULT_JOB_CONCURRENCY = 2
UPLOAD_RUN_ID_RE = re.compile(r"Uploaded run ([^\s]+) to")
DEFAULT_JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-5.4")
# Matches dashboard ids (foo__root_mainagent_t0) and bundled local paths
# (local/core_100/foo__root_mainagent_t0).
_RESULTS_EVAL_ID_RE = re.compile(r"^.+__root_[a-zA-Z0-9-]+_t\d+$")

STALE_JOB_MINUTES = 10


def resolve_dashboard_url(api_base: str | None = None) -> str:
    """Prefer explicit CLI/shell dashboard URL over values loaded from .env."""
    if api_base and api_base.strip():
        return api_base.strip().rstrip("/")
    if _SHELL_DASHBOARD_URL and _SHELL_DASHBOARD_URL.strip():
        return _SHELL_DASHBOARD_URL.strip().rstrip("/")
    return dashboard_api_base()


@dataclass(frozen=True)
class EvalJob:
    id: str
    batch_id: str
    dataset_id: str
    model: str
    tag: str
    config: dict[str, Any]


class DashboardClient:
    def __init__(self, api_base: str | None = None, runner_id: str = "local-runner") -> None:
        self.base = resolve_dashboard_url(api_base)
        self.runner_id = runner_id
        self.headers = build_dashboard_headers(content_type=True)

    def _url(self, path: str) -> str:
        return f"{self.base}{path}"

    def tick_schedules(self) -> int:
        resp = httpx.post(
            self._url("/eval-runner/schedules/tick"),
            headers=self.headers,
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return int(data.get("enqueued_batches", 0))

    def claim_job(self) -> EvalJob | None:
        resp = httpx.post(
            self._url("/eval-runner/jobs/claim"),
            headers=self.headers,
            json={"runner_id": self.runner_id},
            timeout=30.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        raw = payload.get("job")
        if not raw:
            return None
        return EvalJob(
            id=str(raw["id"]),
            batch_id=str(raw["batch_id"]),
            dataset_id=str(raw["dataset_id"]),
            model=str(raw.get("model") or ""),
            tag=str(raw["tag"]),
            config=dict(raw.get("config") or {}),
        )

    def patch_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        phase: str | None = None,
        progress: dict[str, Any] | None = None,
        run_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        body: dict[str, Any] = {}
        if status is not None:
            body["status"] = status
        if phase is not None:
            body["phase"] = phase
        if progress is not None:
            body["progress"] = progress
        if run_id is not None:
            body["run_id"] = run_id
        if error_message is not None:
            body["error_message"] = error_message

        resp = httpx.patch(
            self._url(f"/eval-runner/jobs?id={job_id}"),
            headers=self.headers,
            json=body,
            timeout=30.0,
        )
        resp.raise_for_status()


def _resolve_git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def _hostname() -> str:
    return socket.gethostname()


DEFAULT_EVAL_AGENT_NAME = "MainAgent"


@lru_cache(maxsize=1)
def _load_registered_eval_environments() -> None:
    """Load configured extension callbacks once so their eval environments are visible."""
    from config import settings as config_settings
    from framework.evals.builtin_environments import register_builtin_eval_environments
    from framework.extensions.loader import load_extensions

    register_builtin_eval_environments()
    if config_settings.AGENTFLOW_EXTENSION_MODULES:
        load_extensions(config_settings.AGENTFLOW_EXTENSION_MODULES, raise_on_failure=True)


def _registered_dataset(dataset_id: str) -> tuple[str, Path | None] | None:
    from framework.extensions.eval_environments import eval_environment_registry

    _load_registered_eval_environments()
    return eval_environment_registry.resolve_dataset(dataset_id)


def _agent_selection_multiplier(config: dict[str, Any]) -> int:
    """Dashboard eval jobs always replay MainAgent once per scenario."""
    _ = config
    return 1


def _repeat_count(config: dict[str, Any]) -> int:
    raw = config.get("repeat")
    if isinstance(raw, int) and raw >= 1:
        return raw
    if isinstance(raw, float) and raw.is_integer() and raw >= 1:
        return int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value >= 1 else 1
    return 1


def _slug_for_tag(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_")[:40]
    return slug or "default"


def _judge_run_tag(job_tag: str, judge_model: str, *, judge_count: int) -> str:
    """Give each judge its own dashboard run tag when a job scores more than one."""
    if judge_count <= 1:
        return job_tag
    return f"{job_tag}_{_slug_for_tag(judge_model)}"


def _judge_models(config: dict[str, Any]) -> list[str]:
    raw = config.get("judge_models")
    models: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                models.append(item.strip())
    if not models:
        single = config.get("judge_model")
        if isinstance(single, str) and single.strip():
            models.append(single.strip())
    if not models:
        models.append(DEFAULT_JUDGE_MODEL)
    unique: list[str] = []
    seen: set[str] = set()
    for model in models:
        if model not in seen:
            seen.add(model)
            unique.append(model)
    return unique


def _job_replay_id(job: EvalJob) -> str:
    """Dashboard replay_id is the job that produced the agent transcript."""
    return job.id


def _local_dataset_path(dataset_id: str) -> Path | None:
    registered = _registered_dataset(dataset_id)
    candidates = []
    if registered is not None and registered[1] is not None:
        candidates.append(registered[1])
    candidates.append(PROJECT_ROOT / "eval_datasets" / "scheduled" / f"dataset_{dataset_id}.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _local_turn_counts(dataset_id: str) -> dict[str, int]:
    local_path = _local_dataset_path(dataset_id)
    if local_path is None:
        return {}
    try:
        payload = json.loads(local_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, list):
        return {}
    counts: dict[str, int] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        scenario_id = item.get("id")
        turns = item.get("turns")
        if isinstance(scenario_id, str) and scenario_id.strip() and isinstance(turns, list):
            counts[scenario_id.strip()] = len(turns)
    return counts


def _load_replay_datasets(dataset_id: str, config: dict[str, Any]):
    dataset_file = config.get("dataset_file")
    if isinstance(dataset_file, str) and dataset_file.strip():
        return load_local_eval_scenarios(dataset_file.strip())

    registered = _registered_dataset(dataset_id)
    if registered is not None and registered[1] is not None:
        return load_local_eval_scenarios(str(registered[1]))

    try:
        return load_eval_scenarios(dataset_id)
    except (ValueError, httpx.HTTPError, OSError):
        return []


def _parse_results_eval_id(line: str) -> str | None:
    if not line.strip():
        return None
    eval_id = line.split("\t", 1)[0].strip()
    if not _RESULTS_EVAL_ID_RE.fullmatch(eval_id):
        return None
    return eval_id


def _iter_results_eval_ids(results_path: Path):
    with results_path.open("r", encoding="utf-8") as handle:
        if not handle.readline():
            return
        for line in handle:
            eval_id = _parse_results_eval_id(line)
            if eval_id is not None:
                yield eval_id


def _expected_turn_counts(dataset_id: str, config: dict[str, Any]) -> dict[str, int]:
    datasets = _load_replay_datasets(dataset_id, config)
    agent_multiplier = _agent_selection_multiplier(config)
    repeat = _repeat_count(config)
    if datasets:
        return {
            dashboard_scenario_id(dataset.id): len(dataset.turns) * agent_multiplier * repeat for dataset in datasets
        }

    local_counts = _local_turn_counts(dataset_id)
    if local_counts:
        return {
            dashboard_scenario_id(scenario_id): turns * agent_multiplier * repeat
            for scenario_id, turns in local_counts.items()
        }
    return {}


def _estimate_total_turns(dataset_id: str, config: dict[str, Any]) -> int:
    expected = _expected_turn_counts(dataset_id, config)
    return sum(expected.values())


def _estimate_total_scenarios(dataset_id: str, config: dict[str, Any] | None = None) -> int:
    if config is None:
        config = {}
    return len(_expected_turn_counts(dataset_id, config))


def _count_completed_turns(results_path: Path, _dataset_id: str, _config: dict[str, Any]) -> int:
    if not results_path.exists():
        return 0
    return sum(1 for _eval_id in _iter_results_eval_ids(results_path))


def _count_completed_scenarios(
    results_path: Path,
    dataset_id: str,
    config: dict[str, Any],
) -> int:
    expected_rows = _expected_turn_counts(dataset_id, config)
    if not expected_rows or not results_path.exists():
        return 0

    rows_by_scenario: dict[str, int] = {}
    for eval_id in _iter_results_eval_ids(results_path):
        scenario_id = dashboard_scenario_id(eval_id)
        rows_by_scenario[scenario_id] = rows_by_scenario.get(scenario_id, 0) + 1

    completed = 0
    for scenario_id, needed in expected_rows.items():
        if rows_by_scenario.get(scenario_id, 0) >= needed:
            completed += 1
    return completed


def _progress_poller(
    client: DashboardClient,
    job_id: str,
    results_path: Path,
    dataset_id: str,
    config: dict[str, Any],
    total: int,
    stop_event: threading.Event,
) -> None:
    while not stop_event.wait(3.0):
        completed = _count_completed_scenarios(results_path, dataset_id, config)
        client.patch_job(
            job_id,
            status="running",
            phase="replay",
            error_message="",
            progress={
                "phase": "replay",
                "completed": completed,
                "total": total or None,
                "message": f"Replay {completed}/{total or '?'} scenarios",
            },
        )


def _extract_error_message(output: str, fallback: str) -> str:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped.startswith("Upload failed:"):
            return stripped.removeprefix("Upload failed:").strip()
        if stripped.startswith("ERROR:"):
            return stripped.removeprefix("ERROR:").strip()
        if "connection refused at" in stripped.lower():
            return stripped
        if "Preflight failed" in stripped:
            return "Preflight failed — is AgentFlow running? Try: make dev-db"
        if stripped.startswith("[FAIL] Agentflow server:"):
            return stripped.removeprefix("[FAIL]").strip()
        if stripped.startswith("✗ Agentflow server:"):
            return stripped.lstrip("✗ ").strip()
    if "ConnectError" in output or "connection refused" in output.lower():
        return "Cannot reach AgentFlow API. Start it with: make dev-db (expected at http://localhost:8001)"
    if "ReadError" in output or "ReadTimeout" in output:
        return (
            "AgentFlow API connection dropped. Ensure `make dev-db` is running and healthy at the configured base URL."
        )
    if "health check timed out" in output.lower():
        return (
            "AgentFlow health check timed out. For eval runs use `make dev-db-eval` (no hot reload) "
            "and run pending migrations with `make db-migrate-docker`."
        )
    return fallback


def _forced_runner_base_url() -> str | None:
    """Hosted CI override so queued localhost job configs cannot leak into GHA."""
    forced = os.environ.get("EVAL_RUNNER_FORCE_BASE_URL", "").strip()
    return forced.rstrip("/") if forced else None


def _effective_job_config(config: dict[str, Any]) -> dict[str, Any]:
    effective = dict(config)
    forced = _forced_runner_base_url()
    if forced:
        effective["base_url"] = forced
        effective["auth_mode"] = "m2m"
    return effective


def _resolve_base_url(config: dict[str, Any]) -> str:
    forced = _forced_runner_base_url()
    if forced:
        return forced
    raw = config.get("base_url")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().rstrip("/")
    env_url = os.environ.get("AGENTFLOW_URL") or os.environ.get("EVAL_BASE_URL")
    if env_url and env_url.strip():
        return env_url.strip().rstrip("/")
    return "http://localhost:8001"


def _resolve_eval_environment(job: EvalJob, config: dict[str, Any]) -> str | None:
    raw = config.get("eval_environment")
    if isinstance(raw, str) and raw.strip():
        eval_environment = raw.strip()
        from framework.extensions.eval_environments import eval_environment_registry

        _load_registered_eval_environments()
        eval_environment_registry.require(eval_environment)
        return eval_environment
    registered = _registered_dataset(job.dataset_id)
    return registered[0] if registered is not None else None


def _resolve_dataset_file(job: EvalJob, config: dict[str, Any]) -> str | None:
    raw = config.get("dataset_file")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    registered = _registered_dataset(job.dataset_id)
    if registered is None or registered[1] is None:
        return None
    return str(registered[1])


def _subprocess_env(config: dict[str, Any]) -> dict[str, str]:
    """Preserve the runner's dashboard URL/token across subprocess .env overrides."""
    env = os.environ.copy()
    env["EVALS_DASHBOARD_URL"] = resolve_dashboard_url()
    token = os.environ.get("EVALS_API_TOKEN", "").strip()
    if token:
        env["EVALS_API_TOKEN"] = token
    base_url = _resolve_base_url(config)
    env["AGENTFLOW_URL"] = base_url
    env["EVAL_BASE_URL"] = base_url
    return env


def _check_agentflow_health(base_url: str) -> str | None:
    """Return an error message when AgentFlow is unreachable."""
    try:
        resp = httpx.get(f"{base_url}/health", timeout=5.0)
    except httpx.ConnectError:
        return f"AgentFlow not reachable at {base_url}. Start it with: cd agentflow && make dev-db"
    except httpx.ReadError as exc:
        return (
            f"AgentFlow at {base_url} reset the connection ({exc}). "
            "The container is likely crash-looping — run: docker logs agentflow-dev. "
            "Common local fix: set CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=false in .env "
            "or ENVIRONMENT=development, then restart with make dev-db."
        )
    except httpx.HTTPError as exc:
        return f"AgentFlow health check failed at {base_url}: {exc}"

    if resp.status_code != 200:
        return f"AgentFlow at {base_url} returned HTTP {resp.status_code}"

    try:
        payload = resp.json()
    except ValueError:
        return f"AgentFlow at {base_url} returned a non-JSON health response"

    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in ("healthy", "degraded"):
        return f"AgentFlow at {base_url} is not healthy (status={status!r})"
    return None


def _append_m2m_args(cmd: list[str]) -> None:
    """Forward M2M credentials from the environment to run.py when configured."""
    env_map = {
        "--m2m-tenant": "EVAL_M2M_TENANT",
        "--m2m-user-id": "EVAL_M2M_USER_ID",
        "--m2m-auth0-domain": "AGENTFLOW_M2M_AUTH0_DOMAIN",
        "--m2m-client-id": "EVAL_M2M_CLIENT_ID",
        "--m2m-client-secret": "EVAL_M2M_CLIENT_SECRET",
        "--m2m-audience": "EVAL_M2M_AUDIENCE",
        "--m2m-scope": "EVAL_M2M_SCOPE",
        "--m2m-token-url": "EVAL_M2M_TOKEN_URL",
        "--auth-token": "EVAL_M2M_TOKEN",
    }
    for flag, env_key in env_map.items():
        value = os.environ.get(env_key)
        if value and value.strip():
            cmd.extend([flag, value.strip()])


def _m2m_configured() -> bool:
    tenant = os.environ.get("EVAL_M2M_TENANT", "").strip()
    user_id = os.environ.get("EVAL_M2M_USER_ID", "").strip()
    token = os.environ.get("EVAL_M2M_TOKEN", "").strip()
    has_client = all(
        os.environ.get(key, "").strip() for key in ("EVAL_M2M_CLIENT_ID", "EVAL_M2M_CLIENT_SECRET", "EVAL_M2M_AUDIENCE")
    )
    return bool(tenant and user_id and (token or has_client))


def _resolve_auth_mode(config: dict[str, Any]) -> str:
    if _forced_runner_base_url():
        return "m2m"
    raw = config.get("auth_mode")
    mode = raw.strip().lower() if isinstance(raw, str) and raw.strip() else "auto"
    if mode == "m2m" and not _m2m_configured():
        print(
            "WARNING: job requested auth_mode=m2m but M2M credentials are not configured; using auto",
            file=sys.stderr,
        )
        return "auto"
    return mode


def _build_run_cmd(job: EvalJob, results_path: Path, config: dict[str, Any]) -> list[str]:
    dataset_file = _resolve_dataset_file(job, config)
    if dataset_file:
        cmd = [
            sys.executable,
            "-m",
            "scripts.eval.run",
            "--dataset-file",
            dataset_file,
            "--tag",
            job.tag,
            "--output",
            str(results_path),
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "scripts.eval.run",
            "--dataset",
            job.dataset_id,
            "--tag",
            job.tag,
            "--output",
            str(results_path),
        ]

    if job.model:
        cmd.extend(["--model", job.model])

    base_url = _resolve_base_url(config)
    cmd.extend(["--base-url", base_url])

    auth_mode = _resolve_auth_mode(config)
    eval_environment = _resolve_eval_environment(job, config)
    # auto may resolve to user auth from .env tokens, but eval-environment needs M2M or none+dev bypass
    if eval_environment and auth_mode == "auto" and not _m2m_configured():
        auth_mode = "none"
    cmd.extend(["--auth-mode", auth_mode])

    _append_m2m_args(cmd)

    # Eval runner jobs always use MainAgent; ignore legacy queued config values.
    cmd.extend(["--agent-selection", "single", "--agent-name", DEFAULT_EVAL_AGENT_NAME])

    if eval_environment:
        cmd.extend(["--eval-environment", eval_environment])
        if auth_mode in {"none", "auto"}:
            cmd.append("--allow-unauthenticated-eval-environment")

    skip_preflight = config.get("skip_preflight", True)
    if skip_preflight is not False:
        cmd.append("--skip-preflight")

    concurrency = config.get("concurrency")
    if isinstance(concurrency, int) and concurrency > 1:
        cmd.extend(["--concurrency", str(concurrency)])

    repeat = _repeat_count(config)
    if repeat > 1:
        cmd.extend(["--repeat", str(repeat)])

    server_wait = config.get("server_wait_seconds")
    if isinstance(server_wait, (int, float)) and server_wait >= 0:
        cmd.extend(["--server-wait-seconds", str(server_wait)])
    elif os.environ.get("EVAL_SERVER_WAIT_SECONDS"):
        cmd.extend(["--server-wait-seconds", os.environ["EVAL_SERVER_WAIT_SECONDS"]])
    else:
        cmd.extend(["--server-wait-seconds", "120"])

    if results_path.is_file() and results_path.stat().st_size > 0:
        cmd.append("--resume")

    return cmd


def _build_judge_cmd(
    job: EvalJob,
    results_path: Path,
    scored_path: Path,
    config: dict[str, Any],
    judge_model: str | None = None,
) -> list[str]:
    dataset_file = _resolve_dataset_file(job, config)
    if dataset_file:
        cmd = [
            sys.executable,
            "-m",
            "scripts.eval.judge",
            "--dataset-file",
            dataset_file,
            "--results",
            str(results_path),
            "--output",
            str(scored_path),
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "scripts.eval.judge",
            "--dataset",
            job.dataset_id,
            "--results",
            str(results_path),
            "--output",
            str(scored_path),
        ]

    resolved_judge = judge_model.strip() if isinstance(judge_model, str) and judge_model.strip() else None
    if resolved_judge is None:
        config_judge = config.get("judge_model")
        if isinstance(config_judge, str) and config_judge.strip():
            resolved_judge = config_judge.strip()
    if resolved_judge:
        cmd.extend(["--judge-model", resolved_judge])

    judge_concurrency = config.get("judge_concurrency")
    if isinstance(judge_concurrency, int) and judge_concurrency > 1:
        cmd.extend(["--concurrency", str(judge_concurrency)])

    return cmd


def _build_upload_cmd(
    job: EvalJob,
    scored_path: Path,
    _config: dict[str, Any],
    commit: str,
    api_base: str,
    *,
    tag: str | None = None,
    judge_model: str | None = None,
    replay_id: str | None = None,
    include_traces: bool = True,
) -> list[str]:
    output_dir = scored_path.parent
    run_log = output_dir / "results.log"
    trace_jsonl = output_dir / "results.traces.jsonl"
    cmd = [
        sys.executable,
        "-m",
        "scripts.eval.upload",
        "--scored",
        str(scored_path),
        "--dataset-id",
        job.dataset_id,
        "--tag",
        tag or job.tag,
        "--commit",
        commit,
        "--api-base",
        api_base,
    ]
    if isinstance(judge_model, str) and judge_model.strip():
        resolved_judge = judge_model.strip()
    else:
        config_judge = _config.get("judge_model")
        resolved_judge = config_judge.strip() if isinstance(config_judge, str) and config_judge.strip() else None
    if resolved_judge:
        cmd.extend(["--judge-model", resolved_judge])
    if isinstance(replay_id, str) and replay_id.strip():
        cmd.extend(["--replay-id", replay_id.strip()])
    if run_log.is_file():
        cmd.extend(["--run-log", str(run_log)])
    if include_traces and trace_jsonl.is_file():
        cmd.extend(["--trace-jsonl", str(trace_jsonl)])
    return cmd


def _run_subprocess(cmd: list[str], *, config: dict[str, Any]) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
        env=_subprocess_env(config),
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    return proc.returncode, output


def execute_job(client: DashboardClient, job: EvalJob) -> None:
    config = _effective_job_config(job.config)
    base_url = _resolve_base_url(config)
    health_error = _check_agentflow_health(base_url)
    if health_error:
        client.patch_job(
            job.id,
            status="failed",
            phase="done",
            error_message=health_error,
            progress={"phase": "replay", "message": health_error},
        )
        print(f"Job {job.id} skipped: {health_error}", file=sys.stderr)
        return

    output_dir = Path(default_eval_artifact_dir()) / "runner" / job.id
    output_dir.mkdir(parents=True, exist_ok=True)
    results_path = output_dir / "results.tsv"
    total = _estimate_total_scenarios(job.dataset_id, config)

    client.patch_job(
        job.id,
        status="running",
        phase="replay",
        progress={
            "phase": "replay",
            "completed": 0,
            "total": total or None,
            "message": f"Starting replay ({total or '?'} scenarios)",
        },
    )

    stop_event = threading.Event()
    poller = threading.Thread(
        target=_progress_poller,
        args=(client, job.id, results_path, job.dataset_id, config, total, stop_event),
        daemon=True,
    )
    poller.start()

    run_cmd = _build_run_cmd(job, results_path, config)
    dataset_file = _resolve_dataset_file(job, config)
    if dataset_file:
        print(f"Using bundled dataset file: {dataset_file}")
    run_code, run_output = _run_subprocess(run_cmd, config=config)
    stop_event.set()
    poller.join(timeout=1.0)

    if run_code != 0:
        client.patch_job(
            job.id,
            status="failed",
            phase="done",
            error_message=_extract_error_message(
                run_output,
                f"Replay failed with exit code {run_code}",
            ),
            progress={"phase": "replay", "message": "Replay failed"},
        )
        return

    judges = _judge_models(config)
    print(
        f"Scoring {len(judges)} judge(s) on the same replay for job {job.id}: {', '.join(judges)}",
        flush=True,
    )
    upload_enabled = config.get("upload", True)
    uploaded_runs: list[dict[str, str]] = []
    commit = _resolve_git_commit()
    api_base = resolve_dashboard_url(config.get("dashboard_url"))

    for index, judge_model in enumerate(judges):
        scored_name = "scored.tsv" if len(judges) == 1 else f"scored_{_slug_for_tag(judge_model)}.tsv"
        scored_path = output_dir / scored_name
        judge_label = f"{judge_model} ({index + 1}/{len(judges)})"
        client.patch_job(
            job.id,
            status="running",
            phase="judge",
            progress={
                "phase": "judge",
                "message": f"Scoring with LLM judge {judge_label}",
            },
        )

        judge_cmd = _build_judge_cmd(job, results_path, scored_path, config, judge_model=judge_model)
        judge_code, _judge_output = _run_subprocess(judge_cmd, config=config)
        if judge_code != 0:
            client.patch_job(
                job.id,
                status="failed",
                phase="done",
                error_message=f"Judge {judge_model} failed with exit code {judge_code}",
                progress={"phase": "judge", "message": f"Judge failed ({judge_model})"},
            )
            return

        if upload_enabled is False:
            continue

        upload_tag = _judge_run_tag(job.tag, judge_model, judge_count=len(judges))
        client.patch_job(
            job.id,
            status="running",
            phase="upload",
            progress={
                "phase": "upload",
                "message": f"Uploading {judge_label} to dashboard",
            },
        )
        upload_cmd = _build_upload_cmd(
            job,
            scored_path,
            config,
            commit,
            api_base,
            tag=upload_tag,
            judge_model=judge_model,
            replay_id=_job_replay_id(job),
            include_traces=True,
        )
        upload_code, upload_output = _run_subprocess(upload_cmd, config=config)
        if upload_code != 0:
            client.patch_job(
                job.id,
                status="failed",
                phase="done",
                error_message=_extract_error_message(
                    upload_output,
                    f"Upload failed with exit code {upload_code} ({judge_model})",
                ),
                progress={"phase": "upload", "message": f"Upload failed ({judge_model})"},
            )
            return

        match = UPLOAD_RUN_ID_RE.search(upload_output)
        if match:
            uploaded_runs.append({"judge_model": judge_model, "run_id": match.group(1)})
            remaining = len(judges) - (index + 1)
            client.patch_job(
                job.id,
                status="running",
                phase="upload",
                run_id=uploaded_runs[0]["run_id"],
                progress={
                    "phase": "upload",
                    "message": (
                        f"Uploaded {judge_label}"
                        if remaining == 0
                        else f"Uploaded {judge_label}; {remaining} judge run{'s' if remaining != 1 else ''} remaining"
                    ),
                    "run_ids": list(uploaded_runs),
                },
            )

    if upload_enabled is False:
        client.patch_job(
            job.id,
            status="completed",
            phase="done",
            progress={"phase": "done", "message": "Completed (upload skipped)"},
        )
        return

    run_id = uploaded_runs[0]["run_id"] if uploaded_runs else None
    if len(uploaded_runs) != len(judges):
        client.patch_job(
            job.id,
            status="failed",
            phase="done",
            run_id=run_id,
            error_message=(f"Expected {len(judges)} judge uploads, got {len(uploaded_runs)}"),
            progress={
                "phase": "upload",
                "message": f"Missing judge uploads ({len(uploaded_runs)}/{len(judges)})",
                "run_ids": uploaded_runs,
            },
        )
        return

    client.patch_job(
        job.id,
        status="completed",
        phase="done",
        run_id=run_id,
        progress={
            "phase": "done",
            "message": f"Completed ({len(uploaded_runs)} judge run{'s' if len(uploaded_runs) != 1 else ''})",
            "run_ids": uploaded_runs,
        },
    )


def _run_claimed_job(client: DashboardClient, job: EvalJob) -> None:
    repeat = _repeat_count(job.config)
    repeat_label = f" repeat={repeat}" if repeat > 1 else ""
    judges = _judge_models(job.config)
    judge_label = f" judges={','.join(judges)}" if judges else ""
    print(
        f"Running job {job.id}: dataset={job.dataset_id} model={job.model or 'default'}"
        f"{repeat_label}{judge_label} tag={job.tag}"
    )
    try:
        execute_job(client, job)
        print(f"Job {job.id} finished")
    except httpx.HTTPError as exc:
        print(f"Failed to update job status: {exc}", file=sys.stderr)
    except OSError as exc:
        with contextlib.suppress(httpx.HTTPError):
            client.patch_job(
                job.id,
                status="failed",
                phase="done",
                error_message=str(exc),
            )
        print(f"Job {job.id} failed: {exc}", file=sys.stderr)


def _claim_next_job(client: DashboardClient) -> EvalJob | None:
    try:
        return client.claim_job()
    except httpx.HTTPError as exc:
        print(f"Claim failed: {exc}", file=sys.stderr)
        return None


def run_daemon(
    *,
    poll_seconds: float,
    api_base: str | None,
    runner_id: str,
    once: bool,
    until_idle: bool = False,
    job_concurrency: int = DEFAULT_JOB_CONCURRENCY,
) -> int:
    client = DashboardClient(api_base=api_base, runner_id=runner_id)
    workers = 1 if once else max(1, job_concurrency)
    mode = "once" if once else "until-idle" if until_idle else "daemon"
    print(
        f"Eval runner started (mode={mode}, poll={poll_seconds}s, jobs={workers}, "
        f"dashboard={client.base}, id={runner_id})"
    )
    forced = _forced_runner_base_url()
    if forced:
        print(f"Forcing AgentFlow base URL to {forced} (EVAL_RUNNER_FORCE_BASE_URL)", file=sys.stderr)
    else:
        print(
            "Tip: start AgentFlow with `make dev-db-eval` (no hot reload) before long CORE-100 batches.",
            file=sys.stderr,
        )
        if "syncly-prod.workers.dev" in client.base:
            print(
                "WARNING: Using production dashboard from a local runner. "
                "For local dashboard: EVALS_DASHBOARD_URL=http://localhost:8787/api",
                file=sys.stderr,
            )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        in_flight: set[Future[None]] = set()
        while True:
            try:
                enqueued = client.tick_schedules()
                if enqueued:
                    print(f"Enqueued {enqueued} scheduled batch(es)")
            except httpx.HTTPError as exc:
                print(f"Schedule tick failed: {exc}", file=sys.stderr)

            still_running: set[Future[None]] = set()
            for future in in_flight:
                if future.done():
                    future.result()
                else:
                    still_running.add(future)
            in_flight = still_running

            claimed = 0
            while len(in_flight) < workers:
                job = _claim_next_job(client)
                if not job:
                    break
                in_flight.add(pool.submit(_run_claimed_job, client, job))
                claimed += 1
                if once:
                    break

            if once:
                for future in in_flight:
                    future.result()
                if claimed == 0:
                    print("No pending jobs")
                return 0

            if until_idle and not in_flight and claimed == 0:
                print("Queue idle")
                return 0

            if in_flight:
                done, in_flight = wait(in_flight, timeout=poll_seconds, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
            else:
                time.sleep(poll_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(description="Local eval runner daemon for the eval dashboard")
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=float(os.environ.get("EVAL_RUNNER_POLL_SECONDS", DEFAULT_POLL_SECONDS)),
        help="Seconds between queue polls",
    )
    parser.add_argument(
        "--api-base",
        default=_SHELL_DASHBOARD_URL,
        help="Eval dashboard API base URL (shell EVALS_DASHBOARD_URL wins over .env)",
    )
    parser.add_argument(
        "--runner-id",
        default=os.environ.get("EVAL_RUNNER_ID") or f"{_hostname()}-runner",
        help="Runner identity recorded on claimed jobs",
    )
    parser.add_argument(
        "--job-concurrency",
        type=int,
        default=int(os.environ.get("EVAL_RUNNER_JOB_CONCURRENCY", DEFAULT_JOB_CONCURRENCY)),
        help="How many eval jobs to run at once (agent replays can overlap)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one job (or tick schedules) then exit",
    )
    parser.add_argument(
        "--until-idle",
        action="store_true",
        help="Tick schedules, drain pending jobs, then exit when the queue is idle",
    )
    args = parser.parse_args()

    if args.once and args.until_idle:
        print("ERROR: --once and --until-idle cannot be combined", file=sys.stderr)
        return 2
    if args.poll_seconds <= 0:
        print("ERROR: --poll-seconds must be > 0", file=sys.stderr)
        return 2
    if args.job_concurrency < 1:
        print("ERROR: --job-concurrency must be >= 1", file=sys.stderr)
        return 2

    return run_daemon(
        poll_seconds=args.poll_seconds,
        api_base=args.api_base,
        runner_id=args.runner_id,
        once=args.once,
        until_idle=args.until_idle,
        job_concurrency=args.job_concurrency,
    )


if __name__ == "__main__":
    raise SystemExit(main())
