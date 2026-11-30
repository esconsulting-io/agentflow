"""Select a released Core baseline from a consumer's committed package pin, without network or credentials."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

from scripts.build_alpha import alpha_version


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def committed_pin(consumer: Path, pin_path: str, repository: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Expected an exact GitHub owner/repository")
    consumer = consumer.resolve()
    if Path(git(consumer, "rev-parse", "--show-toplevel")).resolve() != consumer:
        raise ValueError("Consumer must be an exact Git checkout root")
    path = PurePosixPath(pin_path)
    if path.is_absolute() or ".." in path.parts or str(path) != pin_path or not path.parts:
        raise ValueError("Pin path must be an exact relative repository path")
    revision = git(consumer, "rev-parse", "HEAD")
    raw = subprocess.check_output(["git", "-C", str(consumer), "show", f"{revision}:{pin_path}"])
    version = raw.decode("ascii").removesuffix("\n")
    tag = "v" + version
    alpha_version(tag)
    return {
        "schema_version": 1,
        "evidence_kind": "committed_consumer_package_pin",
        "consumer_repository": repository,
        "consumer_revision": revision,
        "pin_path": pin_path,
        "pin_sha256": hashlib.sha256(raw).hexdigest(),
        "core_version": version,
        "core_tag": tag,
    }


def released_baseline(pin: dict, core: Path, release_manifest: Path) -> dict:
    if (
        type(pin["schema_version"]) is not int
        or pin["schema_version"] != 1
        or pin["evidence_kind"] != "committed_consumer_package_pin"
        or not re.fullmatch(r"[0-9a-f]{40}", pin["consumer_revision"])
        or not re.fullmatch(r"[0-9a-f]{64}", pin["pin_sha256"])
        or alpha_version(pin["core_tag"]) != pin["core_version"]
    ):
        raise ValueError("Invalid committed pin receipt")
    raw = release_manifest.read_bytes()
    manifest = json.loads(raw)
    # An annotated tag's object SHA is deliberately separate from its execution commit.
    revision = git(core, "rev-parse", "--verify", pin["core_tag"] + "^{commit}")
    if (
        type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
        or manifest["repository"] != "esconsulting-io/agentflow"
        or manifest["tag"] != pin["core_tag"]
        or manifest["version"] != pin["core_version"]
        or manifest["source_sha"] != revision
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
    ):
        raise ValueError("Published Core receipt does not match the committed consumer pin and local release tag")
    return {
        **pin,
        "evidence_kind": "released_consumer_pin_baseline",
        "core_revision": revision,
        "core_tag_object": git(core, "rev-parse", pin["core_tag"]),
        "release_manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "deployment_adoption": "unverified",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    pin = actions.add_parser("pin")
    pin.add_argument("--consumer", type=Path, required=True)
    pin.add_argument("--pin-path", default="agentflow-package.lock")
    pin.add_argument("--repository", required=True)
    bind = actions.add_parser("bind")
    bind.add_argument("--pin-receipt", type=Path, required=True)
    bind.add_argument("--core", type=Path, required=True)
    bind.add_argument("--release-manifest", type=Path, required=True)
    for action in (pin, bind):
        action.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "pin":
            receipt = committed_pin(args.consumer, args.pin_path, args.repository)
        else:
            receipt = released_baseline(json.loads(args.pin_receipt.read_bytes()), args.core, args.release_manifest)
        args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"Baseline selection refused: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
