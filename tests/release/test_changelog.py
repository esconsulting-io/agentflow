"""Release PRs record rc and stable notes in CHANGELOG.md and move main on to the next minor."""

from pathlib import Path
import tempfile
import tomllib
import unittest

from scripts.release.changelog import (
    EXAMPLE_VERSION_PINS,
    apply,
    bump_example_pins,
    insert_section,
    next_minor,
    risk_details,
)

CHANGELOG = """# Changelog

Intro.

## Unreleased

The first public release.

## [0.2.0] - 2026-01-01

Old.
"""
PYPROJECT = '[project]\nname = "agentflow-backend"\nversion = "0.3.0"\n'
LOCK = 'version = 1\n\n[[package]]\nname = "agentflow-backend"\nversion = "0.3.0"\nsource = { editable = "." }\n'
ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = {
    "examples/hello_extension/pyproject.toml": 'dependencies = ["agentflow-backend[brand]==0.3.0"]\n',
    "examples/hello_extension/Dockerfile": "ARG AGENTFLOW_IMAGE=agentflow:0.3.0\nFROM ${AGENTFLOW_IMAGE}\n",
    "examples/hello_extension/README.md": "It pins agentflow-backend 0.3.0 with an extra. Tag `agentflow:0.3.0`.\n",
}
NOTES = "## What's Changed\n### Fixes\n* Fix a thing by @someone in #1\n"


class ChangelogTest(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        (self.root / "CHANGELOG.md").write_text(CHANGELOG)
        (self.root / "pyproject.toml").write_text(PYPROJECT)
        (self.root / "uv.lock").write_text(LOCK)
        for relative, text in EXAMPLE.items():
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root / relative).write_text(text)

    def tearDown(self):
        self._directory.cleanup()

    def test_first_rc_writes_its_section_and_moves_main_to_the_next_minor(self):
        changes = apply(
            self.root,
            tag="v0.3.0rc1",
            notes=NOTES,
            date="2026-12-07",
            migration_risky=False,
            source_ref="refs/heads/main",
        )
        self.assertEqual(len(changes), 3)
        changelog = (self.root / "CHANGELOG.md").read_text()
        self.assertLess(changelog.index("The first public release."), changelog.index("## [0.3.0rc1] - 2026-12-07"))
        self.assertLess(changelog.index("## [0.3.0rc1]"), changelog.index("## [0.2.0]"))
        self.assertIn("### What's Changed\n#### Fixes", changelog)
        self.assertIn('version = "0.4.0"', (self.root / "pyproject.toml").read_text())
        self.assertIn('name = "agentflow-backend"\nversion = "0.4.0"', (self.root / "uv.lock").read_text())
        for relative, text in EXAMPLE.items():
            self.assertEqual((self.root / relative).read_text(), text.replace("0.3.0", "0.4.0"))

    def test_bump_refuses_an_example_pin_it_does_not_know(self):
        for relative, text in (
            ("examples/hello_extension/Dockerfile", "ARG AGENTFLOW_IMAGE=agentflow:latest\n"),
            ("examples/hello_extension/README.md", EXAMPLE["examples/hello_extension/README.md"] + "Core 0.3.0.\n"),
        ):
            with self.subTest(relative=relative):
                (self.root / "CHANGELOG.md").write_text(CHANGELOG)
                for name, original in EXAMPLE.items():
                    (self.root / name).write_text(text if name == relative else original)
                with self.assertRaisesRegex(ValueError, "EXAMPLE_VERSION_PINS"):
                    apply(
                        self.root,
                        tag="v0.3.0rc1",
                        notes=NOTES,
                        date="2026-12-07",
                        migration_risky=False,
                        source_ref="refs/heads/main",
                    )
                self.assertIn('version = "0.3.0"', (self.root / "pyproject.toml").read_text())

    def test_the_real_example_holds_every_pin_at_the_current_version(self):
        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        for relative in EXAMPLE_VERSION_PINS:
            with self.subTest(relative=relative):
                text = (ROOT / relative).read_text()
                self.assertNotIn(version, bump_example_pins(relative, text, version, "99.0.0"))

    def test_stable_after_the_bump_only_writes_notes_and_flags_migration_risk(self):
        apply(
            self.root,
            tag="v0.3.0rc1",
            notes=NOTES,
            date="2026-12-07",
            migration_risky=False,
            source_ref="refs/heads/main",
        )
        changes = apply(
            self.root, tag="v0.3.0", notes=NOTES, date="2026-12-10", migration_risky=True, source_ref="refs/heads/main"
        )
        self.assertEqual(changes, ["CHANGELOG.md: add 0.3.0"])
        changelog = (self.root / "CHANGELOG.md").read_text()
        self.assertLess(changelog.index("## [0.3.0] - 2026-12-10"), changelog.index("## [0.3.0rc1]"))
        self.assertIn("**Migration-risky.**", changelog)
        with self.assertRaisesRegex(ValueError, "already has a section"):
            apply(
                self.root,
                tag="v0.3.0",
                notes=NOTES,
                date="2026-12-10",
                migration_risky=False,
                source_ref="refs/heads/main",
            )

    def test_patch_releases_leave_main_version_alone_and_alphas_get_no_pr(self):
        changes = apply(
            self.root,
            tag="v0.3.1rc1",
            notes="",
            date="2026-12-20",
            migration_risky=False,
            source_ref="refs/heads/release/0.3",
        )
        self.assertEqual(changes, ["CHANGELOG.md: add 0.3.1rc1"])
        self.assertIn("No user-visible changes.", (self.root / "CHANGELOG.md").read_text())
        for tag in ("v0.3.0a216", "v0.4.0.dev1"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                apply(
                    self.root, tag=tag, notes="", date="2026-12-20", migration_risky=False, source_ref="refs/heads/main"
                )

    def test_insertion_without_an_unreleased_section_goes_above_the_newest_release(self):
        text = insert_section("# Changelog\n\n## [0.2.0] - x\n", "0.3.0", "## [0.3.0] - y\n\nNotes.\n\n")
        self.assertEqual(text, "# Changelog\n\n## [0.3.0] - y\n\nNotes.\n\n## [0.2.0] - x\n")
        self.assertEqual(next_minor("0.9.3"), "0.10.0")
        self.assertEqual(next_minor("1.2.0"), "1.3.0")


class RiskDetailsTest(unittest.TestCase):
    def test_each_risky_baseline_is_named_with_its_reason(self):
        evidence = {
            "migration_risky": True,
            "rehearsal": {
                "baselines": [
                    {"version": "0.3.0a216", "upgrade": "passed", "previous_starts_on_new_schema": True},
                    {
                        "version": "0.3.0a211",
                        "upgrade": "passed",
                        "previous_starts_on_new_schema": True,
                        "backward_incompatible_revisions": ["0439_remove_mcp_credential_scope_policy"],
                    },
                    {"version": "0.3.0a200", "upgrade": "passed", "previous_starts_on_new_schema": False},
                    {
                        "version": "0.3.0a199",
                        "upgrade": "passed",
                        "previous_starts_on_new_schema": True,
                        "row_changes": {"tables_with_fewer_rows": {"memories": [6, 4]}},
                    },
                ]
            },
        }
        self.assertEqual(
            risk_details(evidence),
            [
                "From `0.3.0a211`: applies migrations declared not backward compatible: "
                "`0439_remove_mcp_credential_scope_policy`.",
                "From `0.3.0a200`: the previous server does not start on the upgraded schema.",
                "From `0.3.0a199`: leaves fewer rows in `memories`.",
            ],
        )
        self.assertEqual(risk_details({}), [])
