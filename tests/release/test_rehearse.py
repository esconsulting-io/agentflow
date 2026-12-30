"""Migration rehearsal staging, release bytes, verdicts and summaries (docs/releasing.md, section 2.4)."""

from argparse import Namespace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.release import rehearse as rehearsal
from scripts.release.rehearse import (
    RUNTIME_ENV,
    RehearsalError,
    add_reference_pin,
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


class ReferencePinTest(unittest.TestCase):
    def test_a_newer_pin_is_not_an_upgrade_source(self):
        # Every pair is a stable cut that failed because dev-next had moved on to a newer rc.
        for candidate, pin in (("0.20.0", "0.22.0rc1"), ("0.22.0", "0.23.0rc1"), ("0.29.0", "0.30.0rc1")):
            with self.subTest(candidate=candidate):
                self.assertEqual(add_reference_pin(["0.19.0rc1"], pin, candidate_version=candidate), ["0.19.0rc1"])

    def test_the_candidate_itself_is_left_out(self):
        self.assertEqual(add_reference_pin(["0.29.0"], "0.30.0", candidate_version="0.30.0"), ["0.29.0"])

    def test_an_older_pin_is_rehearsed_once(self):
        for pin in ("0.9.0", "0.10.0.dev2", "0.10.0rc1"):
            with self.subTest(pin=pin):
                self.assertEqual(add_reference_pin(["0.8.0"], pin, candidate_version="0.10.0"), ["0.8.0", pin])
        self.assertEqual(add_reference_pin(["0.8.0"], " 0.8.0 ", candidate_version="0.10.0"), ["0.8.0"])

    def test_no_pin_changes_nothing(self):
        for pin in (None, ""):
            with self.subTest(pin=pin):
                self.assertEqual(add_reference_pin(["0.8.0"], pin, candidate_version="0.10.0"), ["0.8.0"])

    def test_a_malformed_pin_is_refused(self):
        with self.assertRaisesRegex(RehearsalError, "reference pin"):
            add_reference_pin([], "main", candidate_version="0.10.0")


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


class RehearsalStagingTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.baselines = ["0.9.0.dev3", "0.10.0rc2"]
        self.args = Namespace(
            candidate_dir=self.work,
            log_dir=self.work / "logs",
            python="3.11",
            baseline=self.baselines,
            reference_pin=None,
            populate=False,
            repository="esconsulting-io/agentflow",
            ledger=self.work / "no-ledger.json",
            run_id="staging",
            keep_databases=False,
        )
        candidate = rehearsal.Installed("0.10.0rc3", self.work / "venv-candidate", "0457_memory_controls")
        self.enterContext(patch.object(rehearsal, "set_up_release", return_value=({"source_sha": "a" * 40}, candidate)))

    def test_all_baselines_remain_available_when_api_access_expires_during_migrations(self):
        api_available = True

        def fetch(version, destination, **_kwargs):
            if not api_available:
                raise RehearsalError("GitHub API quota exhausted")
            destination.mkdir()
            files = {
                f"agentflow_backend-{version}-py3-none-any.whl": version.encode(),
                "core-requirements.txt": b"alembic==1.0\n",
            }
            for name, content in files.items():
                (destination / name).write_bytes(content)
            (destination / "core-release.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "version": version,
                        "files": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
                    }
                )
            )

        def migrate_offline(version, *_args, **_kwargs):
            nonlocal api_available
            api_available = False
            for baseline in self.baselines:
                verify_release_files(self.work / f"baseline-{baseline}", version=baseline)
            return evidence(version)

        with (
            patch.object(rehearsal, "download_release", side_effect=fetch),
            patch.object(rehearsal, "rehearse_baseline", side_effect=migrate_offline),
        ):
            report = rehearsal.rehearse(self.args, self.work)
        self.assertEqual(report["result"], "passed")
        rows = report["baselines"]
        assert isinstance(rows, list)
        self.assertEqual([row["version"] for row in rows], self.baselines)

    def test_failed_staging_reports_the_baseline_failure_without_touching_a_database(self):
        self.args.baseline = [self.baselines[0]]
        with (
            patch.object(rehearsal, "download_release", side_effect=RehearsalError("GitHub API quota exhausted")),
            patch.object(rehearsal, "recreate_database", side_effect=AssertionError("Database touched before staging")),
        ):
            report = rehearsal.rehearse(self.args, self.work)
        self.assertEqual(report["result"], "failed")
        rows = report["baselines"]
        assert isinstance(rows, list)
        self.assertEqual(rows[0]["upgrade"], "failed")
        self.assertEqual(rows[0]["detail"], "download: GitHub API quota exhausted")


class LegacyDownloadTest(unittest.TestCase):
    """Baselines released before a repository move come from the repository their ledger entry names, byte-checked."""

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.wheel = b"legacy wheel"
        self.ledger_path = self.work / "legacy-releases.json"
        entries = [
            {"tag": f"v{version}", "repository": repository, "assets": {self.asset(version): self.digest()}}
            for version, repository in (("0.18.0rc2", "o/legacy"), ("0.19.0rc2", "o/interim"))
        ]
        self.ledger_path.write_text(json.dumps({"releases": entries}))
        self.attempts: list[str] = []

    @staticmethod
    def asset(version: str) -> str:
        return f"agentflow_backend-{version}-py3-none-any.whl"

    def digest(self) -> str:
        return hashlib.sha256(self.wheel).hexdigest()

    def fake_run(self, *, has: set[str], content: bytes):
        def run(command, **_kwargs):
            repository = command[command.index("--repo") + 1]
            self.attempts.append(repository)
            if repository not in has:
                raise RehearsalError("release not found")
            destination = Path(command[command.index("--dir") + 1])
            (destination / self.asset(command[3].removeprefix("v"))).write_bytes(content)
            return ""

        return run

    def download(self, version: str, *, has: set[str], content: bytes) -> None:
        ledger = rehearsal.load_ledger(self.ledger_path)
        self.attempts.clear()
        with patch.object(rehearsal, "_run", side_effect=self.fake_run(has=has, content=content)):
            rehearsal.download_release(
                version,
                self.work / f"baseline-{version}",
                repositories=ledger.sources(version, "o/core"),
                digests=ledger.digests.get(version),
                log=self.work / "log",
            )

    def test_each_ledger_baseline_comes_from_its_own_repository_and_new_releases_from_this_one(self):
        self.download("0.18.0rc2", has={"o/legacy"}, content=self.wheel)
        self.assertEqual(self.attempts, ["o/legacy"])
        self.download("0.19.0rc2", has={"o/interim"}, content=self.wheel)
        self.assertEqual(self.attempts, ["o/interim"])
        # Before the move the interim repository does not exist under its new name; the release is still here.
        self.download("0.19.0rc2", has={"o/core"}, content=self.wheel)
        self.assertEqual(self.attempts, ["o/interim", "o/core"])
        with self.assertRaisesRegex(RehearsalError, "release not found"):
            self.download("0.20.0rc1", has={"o/legacy", "o/interim"}, content=self.wheel)
        self.assertEqual(self.attempts, ["o/core"])

    def test_legacy_bytes_that_differ_from_the_ledger_are_refused(self):
        with self.assertRaisesRegex(RehearsalError, "the ledger recorded"):
            self.download("0.19.0rc2", has={"o/interim"}, content=b"tampered")

    def test_an_entry_without_its_repository_is_refused(self):
        self.ledger_path.write_text(json.dumps({"releases": [{"tag": "v0.18.0rc2", "assets": {}}]}))
        with self.assertRaisesRegex(RehearsalError, "must name the repository of v0.18.0rc2"):
            rehearsal.load_ledger(self.ledger_path)


if __name__ == "__main__":
    unittest.main()
