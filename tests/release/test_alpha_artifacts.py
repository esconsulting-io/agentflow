"""Protect the version and artifact identity consumed by extensions builds."""

from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts.build_alpha import (
    alpha_version,
    manifest_schema,
    release_channel,
    verify_shared_head,
    verify_source,
    write_release_manifest,
)


def _wheel(output: Path, version: str) -> Path:
    wheel = output / f"agentflow_backend-{version}-py3-none-any.whl"
    metadata = EmailMessage()
    metadata["Name"] = "agentflow-backend"
    metadata["Version"] = version
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"agentflow_backend-{version}.dist-info/METADATA", metadata.as_bytes())
    return wheel


class AlphaArtifactsTest(unittest.TestCase):
    def test_only_exact_release_tags_are_accepted(self):
        for tag, channel, schema in (
            ("v0.3.0a12", "alpha", 1),
            ("v0.4.0.dev3", "alpha", 2),
            ("v0.3.0rc1", "rc", 2),
            ("v0.3.0", "stable", 2),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(alpha_version(tag), tag[1:])
                self.assertEqual((release_channel(tag), manifest_schema(tag)), (channel, schema))
        for tag in (
            "v0.3",
            "v0.3.0b1",
            "0.3.0a1",
            "v0.3.0a01",
            "v0.3.0a0",
            "v0.3.0rc0",
            "v0.3.0.dev1+gabc",
            "v0.3.0a1+feature",
            "v0.3.0a1\n",
        ):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                alpha_version(tag)

    def test_manifest_binds_the_exact_wheel_and_dependency_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            wheel = _wheel(output, "0.3.0a12")
            requirements = output / "core-requirements.txt"
            requirements.write_text("httpx==0.28.1\n")
            write_release_manifest(output, tag="v0.3.0a12", source_sha="a" * 40, shared_head_sha="a" * 40)
            manifest = json.loads((output / "core-release.json").read_text())
            self.assertEqual(manifest["version"], "0.3.0a12")
            self.assertEqual(manifest["source_sha"], "a" * 40)
            self.assertEqual(manifest["source_ref"], "refs/heads/main")
            self.assertEqual(manifest["shared_head_sha"], "a" * 40)
            self.assertEqual(
                manifest["files"],
                {
                    wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest(),
                    requirements.name: hashlib.sha256(requirements.read_bytes()).hexdigest(),
                },
            )
            with self.assertRaisesRegex(ValueError, "Wheel identity"):
                write_release_manifest(output, tag="v0.3.0a13", source_sha="a" * 40)
            with self.assertRaisesRegex(ValueError, "exact source commit"):
                write_release_manifest(output, tag="v0.3.0a12", source_sha="a" * 40, shared_head_sha="b" * 40)

    def test_a_superseded_or_legacy_source_cannot_be_published_as_shared(self):
        with patch(
            "scripts.build_alpha.subprocess.check_output", return_value=json.dumps({"object": {"sha": "a" * 40}})
        ):
            verify_shared_head("a" * 40)
            with self.assertRaisesRegex(ValueError, "current main head"):
                verify_shared_head("b" * 40)

    def test_rc_and_stable_manifests_are_v2_with_sdist_and_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            wheel = _wheel(output, "0.3.0rc1")
            (output / "core-requirements.txt").write_text("httpx==0.28.1\n")
            with self.assertRaisesRegex(ValueError, "one sdist"):
                write_release_manifest(output, tag="v0.3.0rc1", source_sha="a" * 40)
            sdist = output / "agentflow_backend-0.3.0rc1.tar.gz"
            sdist.write_bytes(b"sdist")
            evidence = {"rehearsal": {"result": "passed"}, "e2e": {"result": "passed"}}
            (output / "release-evidence.json").write_text(json.dumps(evidence))
            write_release_manifest(output, tag="v0.3.0rc1", source_sha="a" * 40, source_ref="refs/heads/release/0.3")
            manifest = json.loads((output / "core-release.json").read_text())
            self.assertEqual(
                (manifest["schema_version"], manifest["channel"], manifest["source_ref"], manifest["evidence"]),
                (2, "rc", "refs/heads/release/0.3", evidence),
            )
            # Every v1 key keeps its meaning, so a v1 reader that accepts schema 2 needs no other change.
            self.assertEqual(
                (manifest["tag"], manifest["version"], manifest["source_sha"]), ("v0.3.0rc1", "0.3.0rc1", "a" * 40)
            )
            self.assertEqual(
                set(manifest["files"]), {wheel.name, "core-requirements.txt", sdist.name, "release-evidence.json"}
            )
            self.assertNotIn("shared_head_sha", manifest)

    def test_rc_and_stable_may_ship_a_commit_behind_the_branch_head_but_alphas_may_not(self):
        compare = json.dumps({"status": "ahead"})
        with patch("scripts.build_alpha.subprocess.check_output", return_value=compare) as gh:
            verify_source("v0.3.0rc1", "a" * 40, "refs/heads/main")
            verify_source("v0.3.1", "a" * 40, "refs/heads/release/0.3")
            self.assertIn("compare/" + "a" * 40 + "...release/0.3", gh.call_args.args[0][2])
        diverged = json.dumps({"status": "diverged"})
        with (
            patch("scripts.build_alpha.subprocess.check_output", return_value=diverged),
            self.assertRaisesRegex(ValueError, "not on main"),
        ):
            verify_source("v0.3.0rc1", "a" * 40, "refs/heads/main")
        for tag, ref in (("v0.3.0a1", "refs/heads/release/0.3"), ("v0.3.0rc1", "refs/heads/feature")):
            with self.subTest(tag=tag, ref=ref), self.assertRaises(ValueError):
                verify_source(tag, "a" * 40, ref)
