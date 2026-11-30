"""Committed pins and published source receipts select the baseline; dirty pins and tag objects do not."""

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from scripts.eval.adopted_baseline import committed_pin, released_baseline


def fixture_repository(path: Path, files: dict[str, str]) -> tuple[Path, str]:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)

    def git(*args, data=None):
        return subprocess.check_output(
            ["git", "-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            input=data,
            text=True,
        ).strip()

    entries = []
    for name, content in files.items():
        blob = git("hash-object", "-w", "--stdin", data=content)
        entries.append(f"100644 blob {blob}\t{name}\n")
    tree = git("mktree", data="".join(entries))
    revision = git("commit-tree", tree, data="Offline baseline fixture\n")
    git("update-ref", "HEAD", revision)
    return path, revision


@pytest.mark.parametrize("invalid", [None, "source", "tag", "version", "schema", "missing-tag"])
def test_committed_consumer_pin_binds_published_peeled_core_commit_offline(tmp_path, invalid):
    consumer, consumer_revision = fixture_repository(tmp_path / "consumer", {"agentflow-package.lock": "0.3.0a7\n"})
    # The editor's uncommitted upgrade must not silently select an unadopted release.
    (consumer / "agentflow-package.lock").write_text("0.3.0a999\n")
    pin = committed_pin(consumer, "agentflow-package.lock", "fixture/consumer")
    assert pin["core_tag"] == "v0.3.0a7"
    assert pin["consumer_revision"] == consumer_revision
    core, core_revision = fixture_repository(tmp_path / "core", {})
    if invalid != "missing-tag":
        subprocess.run(
            [
                "git",
                "-C",
                str(core),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                "tag",
                "-a",
                "v0.3.0a7",
                "-m",
                "Offline immutable release",
            ],
            check=True,
        )
    manifest = {
        "schema_version": 1,
        "repository": "esconsulting-io/agentflow",
        "tag": "v0.3.0a7",
        "version": "0.3.0a7",
        "source_sha": core_revision,
    }
    if invalid in {"source", "tag", "version", "schema"}:
        key = {"source": "source_sha", "schema": "schema_version"}.get(invalid, invalid)
        manifest[key] = True if invalid == "schema" else "unrelated"
    path = tmp_path / "core-release.json"
    path.write_text(json.dumps(manifest))
    if invalid is not None:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            released_baseline(pin, core, path)
    else:
        receipt = released_baseline(pin, core, path)
        assert receipt["core_revision"] == core_revision
        assert receipt["core_tag_object"] != core_revision
        assert receipt["consumer_revision"] == consumer_revision
        assert receipt["deployment_adoption"] == "unverified"
        assert receipt["release_manifest_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
