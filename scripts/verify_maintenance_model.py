from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
from uuid import UUID

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

_TLC = json.loads((_ROOT / "verification/tlc.json").read_text())


async def rejected_responses_release() -> bool:
    from framework.memory import sleep_time
    from framework.memory.maintenance_progress import MaintenanceClaim

    calls: list[str] = []

    async def finish(_claim, *, completed_seq, **_kwargs):
        calls.append("release" if completed_seq is None else "complete")
        return True

    async def record(_claim, **_kwargs):
        calls.append("record_application")
        return True

    async def abandon(_claim, **_kwargs):
        calls.append("abandon")
        return True

    run = sleep_time._MaintenanceRun(
        conversation_id="model-conversation",
        user_id="model-owner",
        tenant_id="model-tenant",
        agent_id=None,
        runtime_scope_snapshot=None,
        fresh_owner_activity=False,
    )
    claim = MaintenanceClaim(
        conversation_id=run.conversation_id,
        operation="memory",
        token=UUID(int=1),
        after_seq=-1,
        through_seq=1,
        user_id=run.user_id,
        review_digest="a" * 64,
    )
    with (
        patch.object(sleep_time, "finish_maintenance", finish),
        patch.object(sleep_time, "record_maintenance_application", record),
        patch.object(sleep_time, "abandon_maintenance_safely", abandon),
    ):
        for outcome in ("skipped_empty_response", "skipped_malformed", "skipped_invariant", "skipped_oversize"):
            attempt = sleep_time._OperationAttempt(run, "memory")
            attempt.outcome = outcome
            attempt.provider_dispatched = True
            calls.clear()
            await sleep_time._settle_review(claim, attempt, 1)
            if calls != ["release"]:
                return False
    return True


def write_policy(directory: Path, *, replay_pr_1458: bool) -> None:
    from framework.memory.maintenance_progress import ClaimEvidence, ParkedClaim, classify_parked_claim
    from framework.utils.background_retry import MAX_NO_PROGRESS_STREAK

    classifier = classify_parked_claim
    if replay_pr_1458:
        from verification.maintenance.settlement_without_application import (
            classify_parked_claim as historical_classifier,
        )

        classifier = historical_classifier
    complete = []
    release = []
    for operation, outcome in (("memory", "updated"), ("wiki", "wiki_updated")):
        for code in range(8):
            claim = ParkedClaim(
                conversation_id="model-conversation",
                operation=operation,
                token=UUID(int=1),
                completed_seq=-1,
                claimed_through_seq=1,
                review_digest="a" * 64 if code & 1 else None,
                application_outcome=outcome if code & 2 else None,
                reconcile_attempts=0,
                user_id="model-owner",
            )
            disposition = classifier(claim, ClaimEvidence(settled=int(bool(code & 4))))
            case = f'<<"{operation}", {code}>>'
            if disposition in ("complete_applied", "complete_settled"):
                complete.append(case)
            elif disposition == "release_undispatched":
                release.append(case)
    (directory / "MaintenancePolicy.tla").write_text(
        "---- MODULE MaintenancePolicy ----\n"
        f"MaxFailures == {MAX_NO_PROGRESS_STREAK}\n"
        f"RejectedReleases == {str(asyncio.run(rejected_responses_release())).upper()}\n"
        "CompleteCases == {" + ", ".join(complete) + "}\n"
        "ReleaseCases == {" + ", ".join(release) + "}\n"
        "====\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Check maintenance interleavings with TLC and production policy.")
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--java", default="java")
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay-rejected-response", action="store_true")
    mode.add_argument("--replay-pr-1458", action="store_true")
    mode.add_argument("--check-replays", action="store_true")
    args = parser.parse_args()
    jar = args.jar.resolve()
    if sha256(jar.read_bytes()).hexdigest() != _TLC["sha256"]:
        parser.error(f"Expected the unmodified tla2tools.jar from {_TLC['url']}.")
    cases = [("current", args.replay_pr_1458, args.replay_rejected_response, None)]
    if args.check_replays:
        cases += [
            ("pr1458", True, False, "CompletionHasApplication"),
            ("pr2417", False, True, "RejectedResponsesRelease"),
        ]
    with tempfile.TemporaryDirectory(prefix="agentflow-maintenance-model-") as temporary:
        root = args.output.resolve() if args.output else Path(temporary)
        for name, replay_settlement, replay_rejection, expected_violation in cases:
            directory = root / name
            directory.mkdir(parents=True, exist_ok=True)
            write_policy(directory, replay_pr_1458=replay_settlement)
            shutil.copyfile(_ROOT / "verification/maintenance/Maintenance.tla", directory / "Maintenance.tla")
            config = (_ROOT / "verification/maintenance/Maintenance.cfg").read_text()
            if replay_rejection:
                config = config.replace("ReplayRejectedBug = FALSE", "ReplayRejectedBug = TRUE")
            (directory / "Maintenance.cfg").write_text(config)
            result = subprocess.run(
                [args.java, "-XX:+UseParallelGC", "-cp", str(jar), "tlc2.TLC", "-workers", "1", "Maintenance"],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            output = result.stdout + result.stderr
            (directory / "tlc.out").write_text(output)
            print(output)
            if expected_violation:
                if result.returncode == 0 or f"Invariant {expected_violation} is violated" not in output:
                    print(f"Historical replay {name} did not reproduce {expected_violation}.", file=sys.stderr)
                    return 1
            elif result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
