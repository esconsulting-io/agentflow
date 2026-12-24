"""Release evidence: what Release cut proved about a candidate before tagging it, and the stable promotion check.

Release cut writes `release-evidence.json` and puts it in the annotated tag's message, which only the release App can
create (tag ruleset). The publisher copies it into the release (manifest v2, `evidence`), so a release carries proof
bound to its exact bytes (docs/releasing.md, 2.4).

A stable release is a promotion of an rc (docs/releasing.md 2.1, section 4). `promote` refuses unless the rc's own
published evidence says rehearsal and the full e2e suite passed, and the rc has had one working day since publication,
with a link to where it ran (the reference deployment's dev-next: the rc itself or a later build that contains its
commit). The promotion record goes into the stable's evidence.

    python scripts/release/evidence.py assemble --tag v0.3.0rc1 --commit <sha> --channel rc \
        [--rehearsal rehearsal.json] [--e2e passed|failed|not-wired] [--e2e-run URL] [--promotion promotion.json] \
        --output release-evidence.json
    python scripts/release/evidence.py promote --rc-tag v0.3.0rc1 --soak-evidence URL --approved-by LOGIN \
        --output promotion.json
    python scripts/release/evidence.py from-tag --tag v0.3.0rc1 --output release-evidence.json
"""

import argparse
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

REPOSITORY = "esconsulting-io/agentflow"
EVIDENCE = "release-evidence.json"
SOAK_WORKING_DAYS = 1.0
E2E_RESULTS = ("passed", "failed", "not-run", "not-wired")
SOAK_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\S+")
RC_TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)rc[1-9][0-9]*")
TAG_MESSAGE_SUBJECT = "Core release evidence"


class PromotionRefused(ValueError):
    """The rc must not become stable; the message says why."""


def assemble(
    *,
    tag: str,
    commit: str,
    channel: str,
    source_ref: str = "refs/heads/main",
    rehearsal: dict[str, Any] | None,
    e2e: str,
    e2e_run: str | None,
    promotion: dict[str, Any] | None,
    cut_run: str | None,
) -> dict[str, Any]:
    if e2e not in E2E_RESULTS:
        raise ValueError(f"e2e must be one of {', '.join(E2E_RESULTS)}, not {e2e!r}")
    if channel in ("rc", "stable") and rehearsal is None:
        raise ValueError("an rc or stable cut must carry its rehearsal")
    if channel == "stable" and promotion is None:
        raise ValueError("a stable cut must carry its promotion record")
    return {
        "schema_version": 1,
        "tag": tag,
        "commit": commit,
        "channel": channel,
        "source_ref": source_ref,
        "cut_run": cut_run,
        "rehearsal": rehearsal or {"result": "not-run"},
        "migration_risky": bool(rehearsal and rehearsal.get("migration_risky")),
        "e2e": {"result": e2e, "run": e2e_run},
        "promotion": promotion,
    }


def tag_message(evidence: dict[str, Any]) -> str:
    return f"{TAG_MESSAGE_SUBJECT} for {evidence['tag']}\n\n{json.dumps(evidence, indent=2, sort_keys=True)}\n"


def parse_tag_message(message: str) -> dict[str, Any]:
    subject, _, body = message.partition("\n\n")
    if not subject.startswith(TAG_MESSAGE_SUBJECT):
        raise ValueError("The tag carries no release evidence")
    return json.loads(body)


def working_days(start: datetime, end: datetime) -> float:
    """Elapsed Monday-to-Friday time between two instants, in days (UTC calendar)."""
    total = timedelta()
    cursor = start
    while cursor < end:
        next_midnight = datetime.combine(cursor.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        segment_end = min(end, next_midnight)
        if cursor.weekday() < 5:
            total += segment_end - cursor
        cursor = segment_end
    return total / timedelta(days=1)


def check_promotion(
    *,
    rc_tag: str,
    release: dict[str, Any],
    manifest: dict[str, Any],
    evidence_bytes: bytes,
    tag_commit: str,
    soak_evidence: str,
    approved_by: str,
    now: datetime,
) -> dict[str, Any]:
    """Return the promotion record, or refuse."""
    if not RC_TAG.fullmatch(rc_tag):
        raise PromotionRefused(f"{rc_tag!r} is not a release candidate tag")
    if release.get("tag_name") != rc_tag or release.get("draft") or release.get("immutable") is not True:
        raise PromotionRefused(f"{rc_tag} is not a published, immutable release")
    if manifest.get("schema_version") != 2 or manifest.get("tag") != rc_tag or manifest.get("source_sha") != tag_commit:
        raise PromotionRefused(f"{rc_tag}'s manifest does not match its tag and commit")
    if manifest.get("files", {}).get(EVIDENCE) != hashlib.sha256(evidence_bytes).hexdigest():
        raise PromotionRefused(f"{rc_tag}'s release evidence is missing or does not match its manifest")
    evidence = json.loads(evidence_bytes)
    rehearsal = evidence.get("rehearsal", {}).get("result")
    e2e = evidence.get("e2e", {}).get("result")
    if rehearsal != "passed":
        raise PromotionRefused(f"{rc_tag} did not pass rehearsal (rehearsal: {rehearsal})")
    if e2e != "passed":
        raise PromotionRefused(f"{rc_tag} did not pass the full e2e suite (e2e: {e2e})")
    if not SOAK_URL.fullmatch(soak_evidence):
        raise PromotionRefused(
            "soak evidence must link the GitHub run or deployment that ran the rc (reference deployment dev-next)"
        )
    published = datetime.fromisoformat(release["published_at"].replace("Z", "+00:00"))
    soaked = working_days(published, now)
    if soaked < SOAK_WORKING_DAYS:
        raise PromotionRefused(
            f"{rc_tag} was published {soaked:.1f} working days ago; "
            f"stable needs {SOAK_WORKING_DAYS:g} on the reference deployment's dev-next"
        )
    return {
        "rc_tag": rc_tag,
        "rc_commit": tag_commit,
        "rc_published_at": release["published_at"],
        "rc_evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
        "rc_rehearsal": rehearsal,
        "rc_e2e": e2e,
        "rc_e2e_run": evidence.get("e2e", {}).get("run"),
        "migration_risky": bool(evidence.get("migration_risky")),
        "working_days_since_rc": round(soaked, 2),
        "soak_evidence": soak_evidence,
        "approved_by": approved_by,
        "checked_at": now.isoformat(timespec="seconds"),
    }


def _gh_json(*args: str) -> Any:
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True))


def tag_evidence(repository: str, tag: str) -> dict[str, Any]:
    """Read the evidence from the annotated tag's message, through the API (works on a shallow checkout)."""
    ref = _gh_json(f"repos/{repository}/git/ref/tags/{tag}")["object"]
    if ref["type"] != "tag":
        raise ValueError(f"{tag} is a lightweight tag and carries no release evidence")
    return parse_tag_message(_gh_json(f"repos/{repository}/git/tags/{ref['sha']}")["message"])


def _promote(args: argparse.Namespace) -> dict[str, Any]:
    release = _gh_json(f"repos/{args.repository}/releases/tags/{args.rc_tag}")
    commit = _gh_json(f"repos/{args.repository}/commits/{args.rc_tag}")["sha"]
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(
            [
                "gh",
                "release",
                "download",
                args.rc_tag,
                "--repo",
                args.repository,
                "--dir",
                directory,
                "--pattern",
                "core-release.json",
                "--pattern",
                EVIDENCE,
            ],
            check=False,
        )
        manifest_path, evidence_path = Path(directory, "core-release.json"), Path(directory, EVIDENCE)
        if not manifest_path.exists() or not evidence_path.exists():
            raise PromotionRefused(f"{args.rc_tag} has no release evidence; only rcs cut with rehearsal promote")
        return check_promotion(
            rc_tag=args.rc_tag,
            release=release,
            manifest=json.loads(manifest_path.read_text()),
            evidence_bytes=evidence_path.read_bytes(),
            tag_commit=commit,
            soak_evidence=args.soak_evidence,
            approved_by=args.approved_by,
            now=datetime.now(UTC),
        )


def _read_json(path: Path | None) -> dict[str, Any] | None:
    return json.loads(path.read_text()) if path else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repository", default=REPOSITORY)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("assemble")
    build.add_argument("--tag", required=True)
    build.add_argument("--commit", required=True)
    build.add_argument("--channel", required=True, choices=("alpha", "rc", "stable"))
    build.add_argument("--source-ref", default="refs/heads/main")
    build.add_argument("--rehearsal", type=Path)
    build.add_argument("--e2e", default="not-wired", choices=E2E_RESULTS)
    build.add_argument("--e2e-run")
    build.add_argument("--promotion", type=Path)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--tag-message", type=Path, help="also write the annotated tag message here")
    promote = commands.add_parser("promote")
    promote.add_argument("--rc-tag", required=True)
    promote.add_argument("--soak-evidence", required=True)
    promote.add_argument("--approved-by", required=True)
    promote.add_argument("--output", type=Path, required=True)
    from_tag = commands.add_parser("from-tag")
    from_tag.add_argument("--tag", required=True)
    from_tag.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "assemble":
        server, repository, run = (
            os.environ.get(name) for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
        )
        evidence = assemble(
            tag=args.tag,
            commit=args.commit,
            channel=args.channel,
            source_ref=args.source_ref,
            rehearsal=_read_json(args.rehearsal),
            e2e=args.e2e,
            e2e_run=args.e2e_run or None,
            promotion=_read_json(args.promotion),
            cut_run=f"{server}/{repository}/actions/runs/{run}" if run else None,
        )
        args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        if args.tag_message:
            args.tag_message.write_text(tag_message(evidence))
    elif args.command == "promote":
        try:
            record = _promote(args)
        except PromotionRefused as refusal:
            raise SystemExit(f"Promotion refused: {refusal}") from None
        args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        print(json.dumps(record, indent=2, sort_keys=True))
    else:
        evidence = tag_evidence(args.repository, args.tag)
        args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
