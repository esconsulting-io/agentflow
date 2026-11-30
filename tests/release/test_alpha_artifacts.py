"""Protect the version and artifact identity consumed by extensions builds."""

from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts.build_alpha import alpha_version, verify_shared_head, write_release_manifest


class AlphaArtifactsTest(unittest.TestCase):
    def test_only_exact_alpha_tags_are_accepted(self):
        self.assertEqual(alpha_version("v0.3.0a12"), "0.3.0a12")
        for tag in ("v0.3.0", "v0.3.0b1", "0.3.0a1", "v0.3.0a01", "v0.3.0a0", "v0.3.0a1+feature", "v0.3.0a1\n"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                alpha_version(tag)

    def test_manifest_binds_the_exact_wheel_and_dependency_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            wheel = output / "agentflow_backend-0.3.0a12-py3-none-any.whl"
            metadata = EmailMessage()
            metadata["Name"] = "agentflow-backend"
            metadata["Version"] = "0.3.0a12"
            with ZipFile(wheel, "w") as archive:
                archive.writestr("agentflow_backend-0.3.0a12.dist-info/METADATA", metadata.as_bytes())
            requirements = output / "core-requirements.txt"
            requirements.write_text("httpx==0.28.1\n")
            write_release_manifest(output, tag="v0.3.0a12", source_sha="a" * 40, shared_head_sha="a" * 40)
            manifest = json.loads((output / "core-release.json").read_text())
            self.assertEqual(manifest["version"], "0.3.0a12")
            self.assertEqual(manifest["source_sha"], "a" * 40)
            self.assertEqual(manifest["source_ref"], "refs/heads/alpha/shared")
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
            with self.assertRaisesRegex(ValueError, "current alpha/shared head"):
                verify_shared_head("b" * 40)
