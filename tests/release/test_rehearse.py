"""The migration rehearsal's pure logic: baselines, release bytes, verdicts and summary (docs/releasing.md, stage 3)."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.release.rehearse import (
    RUNTIME_ENV,
    RehearsalError,
    build_report,
    classify,
    database_url,
    dedupe_baselines,
    render_summary,
    runtime_env,
    verify_release_files,
)


def evidence(version: str, *, upgrade: str = "passed", starts: bool | None = True, incompatible=()) -> dict:
    return {
        "version": version,
        "baseline_head": "0441_a",
        "candidate_head": "0444_b",
        "upgrade": upgrade,
        "previous_starts_on_new_schema": starts if upgrade == "passed" else None,
        "applied_revisions": ["0442_x", "0443_y", "0444_b"],
        "backward_incompatible_revisions": list(incompatible),
        "detail": "detail | with pipe",
        "duration_seconds": 12.5,
    }


class BaselineTest(unittest.TestCase):
    def test_baselines_are_deduplicated_in_order(self):
        values = ["0.3.0a214", "0.3.0rc1", " 0.3.0a214", "0.3.0", "0.4.0.dev3"]
        self.assertEqual(dedupe_baselines(values), ["0.3.0a214", "0.3.0rc1", "0.3.0", "0.4.0.dev3"])

    def test_no_baselines_is_allowed(self):
        self.assertEqual(dedupe_baselines([]), [])

    def test_a_tag_or_malformed_version_is_refused(self):
        for value in ("v0.3.0a214", "0.3", "0.3.0a0", "0.3.0-rc1", ""):
            with self.subTest(value=value), self.assertRaises(RehearsalError):
                dedupe_baselines([value])

    def test_the_candidate_cannot_be_its_own_baseline(self):
        with self.assertRaisesRegex(RehearsalError, "candidate itself"):
            dedupe_baselines(["0.3.0rc1"], candidate_version="0.3.0rc1")


class ReleaseFilesTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.wheel = self.directory / "agentflow_backend-0.3.0a214-py3-none-any.whl"
        self.wheel.write_bytes(b"wheel bytes")
        (self.directory / "core-requirements.txt").write_text("alembic==1.0\n")

    def write_manifest(self, **overrides) -> None:
        files = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (self.wheel, self.directory / "core-requirements.txt")
        }
        manifest = {"schema_version": 1, "version": "0.3.0a214", "files": files} | overrides
        (self.directory / "core-release.json").write_text(json.dumps(manifest))

    def test_matching_bytes_return_the_wheel(self):
        self.write_manifest()
        manifest, wheel = verify_release_files(self.directory, version="0.3.0a214")
        self.assertEqual(wheel, self.wheel)
        self.assertEqual(manifest["version"], "0.3.0a214")

    def test_changed_bytes_are_refused(self):
        self.write_manifest()
        self.wheel.write_bytes(b"tampered")
        with self.assertRaisesRegex(RehearsalError, "sha256"):
            verify_release_files(self.directory, version="0.3.0a214")

    def test_a_listed_file_that_is_missing_is_refused(self):
        self.write_manifest()
        (self.directory / "core-requirements.txt").unlink()
        with self.assertRaisesRegex(RehearsalError, "missing"):
            verify_release_files(self.directory)

    def test_a_manifest_for_another_version_is_refused(self):
        self.write_manifest()
        with self.assertRaisesRegex(RehearsalError, "expected 0.3.0a216"):
            verify_release_files(self.directory, version="0.3.0a216")

    def test_the_manifest_must_list_one_wheel_and_the_requirements(self):
        self.write_manifest(files={self.wheel.name: hashlib.sha256(b"wheel bytes").hexdigest()})
        with self.assertRaisesRegex(RehearsalError, "exactly one wheel"):
            verify_release_files(self.directory)

    def test_a_listed_path_outside_the_directory_is_refused(self):
        self.write_manifest(
            files={
                self.wheel.name: hashlib.sha256(b"wheel bytes").hexdigest(),
                "core-requirements.txt": "0" * 64,
                "../core-requirements.txt": "0" * 64,
            }
        )
        with self.assertRaisesRegex(RehearsalError, "missing"):
            verify_release_files(self.directory)

    def test_no_manifest_is_refused(self):
        with self.assertRaisesRegex(RehearsalError, "no core-release.json"):
            verify_release_files(self.directory)


class VerdictTest(unittest.TestCase):
    def test_no_baselines_pass_and_are_not_risky(self):
        self.assertEqual(classify([]), {"result": "passed", "migration_risky": False})

    def test_a_failed_upgrade_fails_the_rehearsal(self):
        verdict = classify([evidence("0.3.0rc1"), evidence("0.3.0a214", upgrade="failed")])
        self.assertEqual(verdict["result"], "failed")
        self.assertFalse(verdict["migration_risky"])

    def test_a_baseline_that_cannot_start_is_risky_but_passes(self):
        verdict = classify([evidence("0.3.0rc1"), evidence("0.3.0", starts=False)])
        self.assertEqual(verdict, {"result": "passed", "migration_risky": True})

    def test_a_declared_incompatible_revision_is_risky(self):
        verdict = classify([evidence("0.3.0", incompatible=["0444_b"])])
        self.assertEqual(verdict, {"result": "passed", "migration_risky": True})

    def test_the_report_carries_candidate_baselines_and_verdict(self):
        report = build_report({"version": "0.3.0rc2", "head": "0444_b"}, [evidence("0.3.0rc1")])
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["candidate"], {"version": "0.3.0rc2", "head": "0444_b"})
        self.assertEqual(report["result"], "passed")
        self.assertFalse(report["migration_risky"])
        self.assertEqual(json.loads(json.dumps(report)), report)


class SummaryTest(unittest.TestCase):
    def test_summary_lists_each_baseline_and_escapes_table_cells(self):
        report = build_report(
            {"version": "0.3.0rc2", "head": "0444_b"},
            [evidence("0.3.0rc1", starts=False), evidence("0.3.0a214", upgrade="failed")],
        )
        summary = render_summary(report)
        self.assertIn("## Migration rehearsal for 0.3.0rc2: failed", summary)
        self.assertIn("Migration-risky: **yes**", summary)
        self.assertIn(
            "| 0.3.0rc1 | `0441_a` | nothing (empty database) | passed | not-run | no | 12.5 | detail \\| with pipe |",
            summary,
        )
        self.assertIn("| 0.3.0a214 | `0441_a` | nothing (empty database) | failed | not-run | n/a |", summary)

    def test_summary_keeps_only_the_first_line_of_a_long_detail(self):
        failed = evidence("0.3.0a214", upgrade="failed") | {"detail": "candidate upgrade: failed\n" + "log " * 200}
        row = next(
            line
            for line in render_summary(build_report({"version": "0.3.0rc2"}, [failed])).splitlines()
            if "a214" in line
        )
        self.assertTrue(row.endswith("| candidate upgrade: failed |"))

    def test_summary_without_baselines_says_so(self):
        summary = render_summary(build_report({"version": "0.3.0rc1", "head": "0444_b"}, []))
        self.assertIn(": passed", summary)
        self.assertIn("No baselines were requested.", summary)


class EnvironmentTest(unittest.TestCase):
    def test_database_url_swaps_only_the_database(self):
        admin = "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres?sslmode=disable"
        self.assertEqual(
            database_url(admin, "rehearsal_1"),
            "postgresql+asyncpg://postgres:postgres@localhost:5432/rehearsal_1?sslmode=disable",
        )
        self.assertTrue(database_url(admin, "postgres", plain=True).startswith("postgresql://postgres:postgres@"))

    def test_child_environment_keeps_basics_and_drops_tokens(self):
        base = {"PATH": "/bin", "HOME": "/home/runner", "GH_TOKEN": "secret", "AURORA_ENDPOINT": "prod"}
        env = runtime_env(base, TENANT="rehearsal_1")
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["TENANT"], "rehearsal_1")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("AURORA_ENDPOINT", env)
        self.assertNotIn("AGENTFLOW_ALLOW_NO_DATABASE", env)
        self.assertEqual(env["AGENTFLOW_EXTENSION_MODULES"], "")
        self.assertLessEqual(RUNTIME_ENV.items(), env.items())


if __name__ == "__main__":
    unittest.main()
