"""Previews can never be published or mistaken for a release, and say when they carry off-branch migrations."""

import json
from pathlib import Path
import tempfile
import unittest

from scripts.release.build_preview import preview_version, write_preview_manifest


class PreviewTest(unittest.TestCase):
    def test_preview_versions_are_local_and_sort_below_every_release_of_the_base(self):
        version = preview_version("0.3.0", 17, "ab" * 20)
        self.assertEqual(version, "0.3.0.dev17+gabababababab")
        # PEP 440: a local version ("+...") is rejected by PyPI, and .devN sorts below every aN of the same base.
        self.assertIn("+g", version)
        self.assertIn(".dev", version.split("+")[0])

    def test_bad_inputs_are_refused(self):
        for base, run, sha in (("0.3.0a1", 1, "a" * 40), ("0.3.0", 0, "a" * 40), ("0.3.0", 1, "abc")):
            with self.subTest(base=base, run=run, sha=sha), self.assertRaises(ValueError):
                preview_version(base, run, sha)

    def test_manifest_marks_off_branch_migrations_unsafe_for_shared_databases(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "agentflow_backend-0.3.0.dev1+gabc-py3-none-any.whl").write_bytes(b"wheel")
            (output / "core-requirements.txt").write_text("httpx==0.28.1\n")
            migrations = ["agentflow_core/migrations/versions/0395_experiment.py"]
            write_preview_manifest(
                output,
                version="0.3.0.dev1+gabc",
                source_sha="a" * 40,
                release_branch="origin/main",
                migrations=migrations,
            )
            manifest = json.loads((output / "core-release.json").read_text())
            self.assertEqual(manifest["channel"], "preview")
            self.assertEqual(manifest["off_release_branch_migrations"], migrations)
            self.assertFalse(manifest["shared_database_safe"])
