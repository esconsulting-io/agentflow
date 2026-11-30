#!/usr/bin/env python3
"""Run comparable read/chat loads on prepared tenants; write report.md and campaign.json.

    uv run python benchmarks/load/campaign.py run campaign.json
    uv run python benchmarks/load/campaign.py cleanup campaign.json <result directory>

The credential command prints token, tenant, canonical user_id, scope_key and
expires_at as JSON. It runs without a shell, before each stage and cleanup.
No tenant is provisioned or deleted. Only run-owned conversations are removed.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import TextIO
import uuid

import httpx
import psutil
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from benchmarks.load.campaign_api import CREDENTIAL_REQUEST_WINDOW_SECONDS, CampaignAPI, campaign_lock  # noqa: E402
from benchmarks.load.campaign_config import Campaign, stages  # noqa: E402
from benchmarks.load.campaign_results import assess, save_report  # noqa: E402
from benchmarks.load.infrastructure import InfrastructureWatch  # noqa: E402


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stage_plan(api: CampaignAPI, prepared: list[dict], stage: dict) -> dict:
    config = api.config
    # Fixture requests renew independently; only measured work needs a stage-long session.
    api.refresh_credentials(stage["tenants"], CREDENTIAL_REQUEST_WINDOW_SECONDS)
    tenants = []
    for tenant in prepared:
        if tenant["name"] in stage["tenants"]:
            tenants.append(
                {
                    **tenant,
                    "actors": [
                        {**actor, "token": api.credentials[(tenant["name"], actor["name"])].token}
                        for actor in tenant["actors"]
                    ],
                }
            )
    conversations = []
    if stage["profile"] == "chat":
        # Allocate one fresh, owned conversation per possible arrival before measuring chat.
        for index in range(stage["rate"] * config.duration_seconds + 1):
            tenant = tenants[index % len(tenants)]
            actor = tenant["actors"][(index // len(tenants)) % len(tenant["actors"])]
            resource = api.create(tenant["name"], actor["name"])
            conversations.append(resource["conversation_id"])
    # Fixture preparation may have taken minutes; refresh again before copying credentials to k6.
    api.refresh_credentials(
        stage["tenants"], config.duration_seconds + config.drain_seconds + CREDENTIAL_REQUEST_WINDOW_SECONDS
    )
    for tenant in tenants:
        for actor in tenant["actors"]:
            actor["token"] = api.credentials[(tenant["name"], actor["name"])].token
    return {
        **stage,
        "stage_id": stage["id"],
        "run_id": api.run_id,
        "base_url": config.base_url,
        "tenants": tenants,
        "conversations": conversations,
        "max_vus": config.max_vus,
        "prompt": config.prompt,
        "model": config.model,
        "expected_answer": config.expected_answer if config.inference == "mocked" else None,
    }


def stop_load(directory: Path) -> None:
    """Stop only the recorded k6 process, also usable after the parent was killed."""
    receipt = directory / "process.json"
    if not receipt.exists():
        return
    recorded = json.loads(receipt.read_text())
    if recorded["pid"] is not None:
        try:
            process = psutil.Process(recorded["pid"])
            if (
                process.create_time() != recorded["created_at"]
                or str(ROOT / "benchmarks/load/campaign.js") not in process.cmdline()
            ):
                raise RuntimeError("Recorded PID no longer identifies this campaign; refusing to signal it")
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=135)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        except psutil.NoSuchProcess:
            pass
    private = Path(recorded["private_directory"])
    if (
        private.parent.resolve() != Path(tempfile.gettempdir()).resolve()
        or not private.name.startswith(f"agentflow-campaign-{directory.name}-")
        or private.is_symlink()
    ):
        raise RuntimeError("Private plan directory does not belong to this campaign")
    shutil.rmtree(private, ignore_errors=True)
    receipt.unlink(missing_ok=True)


def start_load(
    command: list[str], environment: dict[str, str], log: TextIO, directory: Path, private: str
) -> subprocess.Popen:
    """Release the load child only after its PID and private plan are recoverable."""

    def record(pid: int | None, created_at: float | None) -> None:
        receipt = directory / "process.json.partial"
        with receipt.open("w") as handle:
            json.dump({"pid": pid, "created_at": created_at, "private_directory": private}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        receipt.replace(directory / "process.json")

    # A killed parent before Popen still leaves the private plan discoverable.
    record(None, None)
    read_descriptor, write_descriptor = os.pipe()
    child = None
    released = False
    try:
        child = subprocess.Popen(
            [sys.executable, str(ROOT / "benchmarks/load/campaign_launch.py"), str(read_descriptor), *command],
            env=environment,
            stdout=log,
            stderr=log,
            pass_fds=(read_descriptor,),
            start_new_session=True,
        )
        record(child.pid, psutil.Process(child.pid).create_time())
        os.write(write_descriptor, b"\x01")
        released = True
        return child
    finally:
        os.close(read_descriptor)
        os.close(write_descriptor)
        # EOF prevents an unrecorded child from executing if launch fails normally.
        if child is not None and not released:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)


def run_stage(api: CampaignAPI, prepared: list[dict], stage: dict) -> dict:
    config, directory = api.config, api.directory
    plan = stage_plan(api, prepared, stage)
    summary = directory / f"{stage['id']}.summary.json"
    watch = InfrastructureWatch(
        ecs_service=config.ecs_service, aurora_cluster=config.aurora_cluster, region=config.aws_region
    )
    samples = []
    started = utc_now()
    exit_code = 1
    with tempfile.TemporaryDirectory(prefix=f"agentflow-campaign-{api.run_id}-") as private:
        path = Path(private) / "plan.json"
        path.write_text(json.dumps(plan))
        path.chmod(0o600)
        environment = {
            **os.environ,
            "CAMPAIGN_PLAN": str(path),
            "SUMMARY_PATH": str(summary),
            "RATE": str(stage["rate"]),
            "DURATION": f"{config.duration_seconds}s",
            "MAX_VUS": str(config.max_vus),
            "STAGES": "",
        }
        try:
            with watch, (directory / f"{stage['id']}.k6.log").open("w") as log:
                child = start_load(
                    ["k6", "run", "--quiet", str(ROOT / "benchmarks/load/campaign.js")],
                    environment,
                    log,
                    directory,
                    private,
                )
                process = psutil.Process(child.pid)
                process.cpu_percent()
                while child.poll() is None:
                    try:
                        samples.append(
                            {
                                "at": utc_now(),
                                "cpu_percent": process.cpu_percent(),
                                "rss_bytes": process.memory_info().rss,
                            }
                        )
                    except psutil.NoSuchProcess:
                        break
                    time.sleep(1)
                exit_code = child.wait()
        except KeyboardInterrupt:
            exit_code = 130
        finally:
            stop_load(directory)
    measured = json.loads(summary.read_text()) if summary.exists() else {}
    finished = utc_now()
    time.sleep(config.drain_seconds)
    cleanup = api.cleanup(conversation_ids=set(plan["conversations"]))
    metrics = measured.get("metrics", {})
    users = {
        tenant["name"]: sum(
            metrics.get(f"campaign_actor_attempts{{tenant:{tenant['name']},actor:{actor['name']}}}", {})
            .get("values", {})
            .get("count", 0)
            > 0
            for actor in tenant["actors"]
        )
        for tenant in plan["tenants"]
    }
    result = {
        **stage,
        **assess(stage, measured, config.p95_limits_ms, exit_code),
        "started_at": started,
        "finished_at": finished,
        "summary_file": summary.name,
        "users": users,
        "configured_users": {tenant["name"]: len(tenant["actors"]) for tenant in plan["tenants"]},
        "interrupted": exit_code == 130,
        "infrastructure": watch.report(),
        "generator": samples,
        "max_vus": config.max_vus,
        "fresh_conversations_prepared": len(plan["conversations"]),
        "cleanup": cleanup,
    }
    if cleanup["remaining"]:
        result["verdict"] = "Fail"
        result["violations"].append("Stage data cleanup incomplete; remaining stages not run")
    return result


def interrupted(_signum, _frame) -> None:
    raise KeyboardInterrupt


def run_campaign(config: Campaign, results_dir: Path) -> tuple[int, Path]:
    if shutil.which("k6") is None:
        raise RuntimeError("k6 is required")
    matrix = stages(config)
    warmups = sum(len(tenant.actors) for tenant in config.tenants) if "chat" in config.profiles else 0
    chat_turns = warmups + sum(
        stage["rate"] * config.duration_seconds + 1 for stage in matrix if stage["profile"] == "chat"
    )
    if chat_turns > config.max_chat_turns:
        raise RuntimeError(
            f"Campaign needs up to {chat_turns} chat turns including warmup; max_chat_turns is {config.max_chat_turns}"
        )
    run_id = uuid.uuid4().hex
    directory = results_dir / run_id
    directory.mkdir(parents=True, mode=0o700)
    result = {
        "run_id": run_id,
        "started_at": utc_now(),
        "status": "Preparing",
        "stages": [],
        **config.model_dump(exclude={"tenants"}),
        "harness_commit": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip(),
        "harness_dirty": bool(
            subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=normal"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        ),
        "planned_stages": matrix,
        "maximum_chat_turns": chat_turns,
        "actors": {tenant.name: [actor.name for actor in tenant.actors] for tenant in config.tenants},
    }
    signal.signal(signal.SIGTERM, interrupted)
    with campaign_lock(directory):
        api = CampaignAPI(config, directory, run_id)
        save_report(directory, result)
        try:
            prepared = api.prepare()
            result["dataset"] = {
                tenant["name"]: {
                    "actors": len(tenant["actors"]),
                    "conversations_per_actor": config.seed_conversations,
                    "warmup_turns_per_actor": 1 if "chat" in config.profiles else 0,
                }
                for tenant in prepared
            }
            for index, spec in enumerate(matrix):
                stage = {**spec, "id": f"stage-{index + 1:03d}", "duration_seconds": config.duration_seconds}
                result["status"] = "Running"
                result["active_stage"] = stage
                save_report(directory, result)
                print(f"{stage['id']}: {stage['comparison']} {stage['profile']} {stage['rate']}/s", flush=True)
                measured = run_stage(api, prepared, stage)
                result["stages"].append(measured)
                result.pop("active_stage", None)
                save_report(directory, result)
                if measured["verdict"] == "Fail":
                    result["stop_reason"] = f"{stage['id']} failed; remaining stages not run"
                    break
            result["status"] = (
                "Fail"
                if any(stage["verdict"] == "Fail" for stage in result["stages"])
                else (
                    "Inconclusive" if any(stage["verdict"] == "Inconclusive" for stage in result["stages"]) else "Pass"
                )
            )
            if result["stages"] and result["stages"][-1]["interrupted"]:
                result["status"] = "Interrupted"
        except (KeyboardInterrupt, RuntimeError, httpx.HTTPError, KeyError, ValueError, OSError) as error:
            result["status"] = "Interrupted" if isinstance(error, KeyboardInterrupt) else "Fail"
            # HTTP and credential errors may carry private data; diagnostics record the failing class only.
            reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
            result["stop_reason"] = f"Campaign stopped: {reason}; inspect partial summaries and retry cleanup"
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            stop_load(directory)
            time.sleep(config.drain_seconds)
            result["cleanup"] = api.cleanup()
            if result["cleanup"]["remaining"]:
                result["status"] = "Fail"
            result["finished_at"] = utc_now()
            save_report(directory, result)
    return (1 if result["status"] in {"Fail", "Interrupted"} else 0), directory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run", "cleanup"])
    parser.add_argument("manifest", type=Path)
    parser.add_argument(
        "directory", nargs="?", type=Path, help="cleanup: directory containing campaign.json and resources.jsonl"
    )
    parser.add_argument("--results-dir", type=Path, default=ROOT / "tests/results/load/campaigns")
    parser.add_argument("--allow-real-inference", action="store_true")
    args = parser.parse_args()
    try:
        config = Campaign.model_validate_json(args.manifest.read_text())
        if args.command == "cleanup":
            if args.directory is None:
                parser.error("cleanup requires the result directory")
            result = json.loads((args.directory / "campaign.json").read_text())
            if result["base_url"] != config.base_url or result["actors"] != {
                tenant.name: [actor.name for actor in tenant.actors] for tenant in config.tenants
            }:
                raise RuntimeError("Cleanup manifest does not match the recorded target and actors")
            with campaign_lock(args.directory):
                stop_load(args.directory)
                api = CampaignAPI(config, args.directory, result["run_id"])
                result["cleanup"] = api.cleanup()
                if result["status"] in {"Preparing", "Running"}:
                    result["status"] = "Interrupted"
                    result["stop_reason"] = "Recovered cleanup after the campaign process stopped"
                if result["cleanup"]["remaining"]:
                    result["status"] = "Fail"
                    result["stop_reason"] = "Cleanup incomplete; retry cleanup to remove remaining owned conversations"
                save_report(args.directory, result)
                return 1 if result["cleanup"]["remaining"] else 0
        if config.inference == "real" and "chat" in config.profiles and not args.allow_real_inference:
            parser.error("Real chat consumes provider budget; pass --allow-real-inference")
        code, directory = run_campaign(config, args.results_dir)
        print(f"Report: {directory / 'report.md'}")
        return code
    except ValidationError:
        print(
            "Invalid campaign manifest. See benchmarks/load/campaign.example.json. Exclude credentials.",
            file=sys.stderr,
        )
    except (RuntimeError, OSError, ValueError) as error:
        reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"Campaign unavailable: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
