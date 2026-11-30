"""Drain explicitly consented product evaluations; retained legacy jobs fail with migration guidance."""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import contextlib
from dataclasses import dataclass
import os
import socket
import sys
import time
from typing import Any

_SHELL_DASHBOARD_URL = os.environ.get("EVALS_DASHBOARD_URL")

import httpx  # noqa: E402

from scripts.eval.dashboard import build_dashboard_headers, dashboard_api_base  # noqa: E402

DEFAULT_POLL_SECONDS = 5.0
DEFAULT_JOB_CONCURRENCY = 2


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
    claim_token: str | None = None


class DashboardClient:
    def __init__(self, api_base: str | None = None, runner_id: str = "local-runner") -> None:
        self.base = resolve_dashboard_url(api_base)
        self.runner_id = runner_id
        self.headers = build_dashboard_headers(content_type=True)

    def _url(self, path: str) -> str:
        return f"{self.base}{path}"

    def claim_job(self) -> EvalJob | None:
        resp = httpx.post(
            self._url("/eval-runner/jobs/claim"),
            headers=self.headers,
            json={"runner_id": self.runner_id, "capabilities": ["product_eval_v1"]},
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
            claim_token=raw.get("claim_token"),
        )

    def product_execution(self, job_id: str) -> dict[str, Any]:
        from urllib.parse import quote

        response = httpx.get(
            self._url("/eval-runner/product-execution?id=" + quote(job_id, safe="")), headers=self.headers, timeout=30
        )
        response.raise_for_status()
        return response.json()

    def update_product_execution(self, job: EvalJob, **fields: Any) -> dict[str, Any]:
        from urllib.parse import quote

        response = httpx.put(
            self._url("/eval-runner/product-execution?id=" + quote(job.id, safe="")),
            headers=self.headers,
            json={"claim_token": job.claim_token, **fields},
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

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


def _hostname() -> str:
    return socket.gethostname()


def _forced_runner_base_url() -> str | None:
    """Hosted CI override so queued localhost job configs cannot leak into GHA."""
    forced = os.environ.get("EVAL_RUNNER_FORCE_BASE_URL", "").strip()
    return forced.rstrip("/") if forced else None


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
            "Tip: configure EVAL_PRODUCT_API_ORIGIN and the effective human credential before delivering product jobs.",
            file=sys.stderr,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        in_flight: set[Future[None]] = set()
        while True:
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
    parser = argparse.ArgumentParser(description="Product evaluation delivery daemon")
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
        help="How many product jobs to deliver at once",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one product job then exit",
    )
    parser.add_argument(
        "--until-idle",
        action="store_true",
        help="Drain pending jobs, then exit when the queue is idle",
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


def execute_job(client: DashboardClient, job: EvalJob) -> None:
    if job.config.get("engine") != "product":
        message = (
            "Legacy replay/judging is retired. Create a Product run with saved product question sets, "
            "an agent, an explicit positive cost cap and model-call consent. Historical reports remain readable."
        )
        client.patch_job(
            job.id,
            status="failed",
            phase="done",
            error_message=message,
            progress={"phase": "done", "code": "legacy_eval_migration_required", "message": message},
        )
        return
    from scripts.eval.product_queue import execute_product_job

    execute_product_job(client, job)


def _run_claimed_job(client: DashboardClient, job: EvalJob) -> None:
    print(f"Processing product evaluation job {job.id}")
    try:
        execute_job(client, job)
    except httpx.HTTPError as exc:
        print(f"Failed to update job status: {exc}", file=sys.stderr)
    except OSError as exc:
        with contextlib.suppress(httpx.HTTPError):
            client.patch_job(job.id, status="failed", phase="done", error_message=str(exc))
        print(f"Job {job.id} failed: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
