"""Release numbers come from existing tags, never from a person, and channels follow docs/releasing.md 2.1."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.build_alpha import release_base
from scripts.release.next_version import (
    ReleaseRefused,
    base_version,
    check_source_ref,
    next_tag,
    plan,
    previous_release,
    refuse_released_commit,
    rehearsal_baselines,
    releases,
)


class NextVersionTest(unittest.TestCase):
    def test_next_alpha_is_one_more_than_the_highest_on_the_same_base(self):
        tags = ["v0.3.0a9", "v0.3.0a197", "v0.3.0a12", "v0.2.0a400", "archive/main-2026-11", "v0.3.0a01"]
        self.assertEqual(next_tag("alpha", "0.3.0", releases(tags)), "v0.3.0a198")

    def test_a_base_without_an_alpha_stream_gets_dev_builds(self):
        known = releases(["v0.3.0a216", "v0.3.0rc1", "v0.3.0", "v0.4.0.dev1", "v0.4.0.dev7"])
        self.assertEqual(next_tag("alpha", "0.4.0", known), "v0.4.0.dev8")
        self.assertEqual(next_tag("alpha", "0.5.0", known), "v0.5.0.dev1")

    def test_alphas_stop_at_the_first_release_candidate(self):
        known = releases(["v0.3.0a216", "v0.3.0rc1"])
        with self.assertRaisesRegex(ReleaseRefused, "already has a release candidate"):
            next_tag("alpha", "0.3.0", known)
        self.assertEqual(next_tag("rc", "0.3.0", known), "v0.3.0rc2")
        self.assertEqual(next_tag("rc", "0.3.0", releases(["v0.3.0a216"])), "v0.3.0rc1")

    def test_nothing_is_cut_for_a_base_that_is_already_stable(self):
        known = releases(["v0.3.0rc1", "v0.3.0"])
        for channel in ("alpha", "rc"):
            with self.subTest(channel=channel), self.assertRaisesRegex(ReleaseRefused, "already released as stable"):
                next_tag(channel, "0.3.0", known)

    def test_versions_sort_by_pep_440(self):
        ordered = [r.tag for r in releases(["v0.3.0", "v0.4.0.dev1", "v0.3.0rc1", "v0.3.0a216", "v0.3.0a9"])]
        self.assertEqual(ordered, ["v0.3.0a9", "v0.3.0a216", "v0.3.0rc1", "v0.3.0", "v0.4.0.dev1"])
        self.assertEqual(releases(["v0.3.0a01", "v0.3.0b1", "v0.3.0rc0", "v0.3.0.dev1+gabc", "0.3.0"]), [])

    def test_a_commit_ships_once_per_channel(self):
        with self.assertRaisesRegex(ReleaseRefused, "already released as v0.3.0a197"):
            refuse_released_commit("abc", ["v0.3.0a197", "archive/main-2026-11"])
        refuse_released_commit("abc", ["archive/main-2026-11", "preview-x"])
        # The daily rc may land on a commit an alpha already shipped; a stable promotes its rc's commit.
        refuse_released_commit("abc", ["v0.3.0a197"], "rc")
        refuse_released_commit("abc", ["v0.3.0rc1"], "stable")
        with self.assertRaises(ReleaseRefused):
            refuse_released_commit("abc", ["v0.3.0rc1"], "rc")
        with self.assertRaises(ReleaseRefused):
            refuse_released_commit("abc", ["v0.3.0rc1", "v0.3.0"], "stable")

    def test_pyproject_must_hold_a_plain_base_version(self):
        self.assertEqual(base_version('[project]\nversion = "0.3.0"\n'), "0.3.0")
        for version in ("0.3.0a1", "0.3", "0.3.0.dev1"):
            with self.subTest(version=version), self.assertRaises(ReleaseRefused):
                base_version(f'[project]\nversion = "{version}"\n')

    def test_only_main_and_patch_branches_cut(self):
        check_source_ref("refs/heads/main", "alpha", "0.3.0")
        check_source_ref("refs/heads/release/0.3", "rc", "0.3.1")
        check_source_ref("refs/heads/release/0.3", "stable", "0.3.1")
        for ref, channel, base in (
            ("refs/heads/feature/x", "rc", "0.3.0"),
            ("refs/heads/release/0.3", "alpha", "0.3.1"),
            ("refs/heads/release/0.3", "rc", "0.4.0"),
            ("refs/heads/release/0.3.1", "rc", "0.3.1"),
            ("refs/tags/v0.3.0", "rc", "0.3.0"),
        ):
            with self.subTest(ref=ref, channel=channel), self.assertRaises(ReleaseRefused):
                check_source_ref(ref, channel, base)

    def test_notes_start_at_the_previous_release_of_the_same_channel(self):
        merged = ["v0.3.0a215", "v0.3.0a216", "v0.3.0rc1", "v0.3.0rc2", "v0.3.0", "v0.4.0.dev1", "v0.4.0rc1"]
        self.assertEqual(previous_release("v0.3.0a216", merged), "v0.3.0a215")
        self.assertEqual(previous_release("v0.3.0rc2", merged), "v0.3.0rc1")
        self.assertEqual(previous_release("v0.4.0rc1", merged), "v0.3.0")
        self.assertIsNone(previous_release("v0.3.0", merged))
        self.assertEqual(previous_release("v0.4.0.dev2", merged + ["v0.4.0.dev2"]), "v0.4.0.dev1")
        # The first rc has no earlier rc or stable: its notes start at the latest alpha.
        self.assertEqual(previous_release("v0.3.0rc1", ["v0.3.0a215", "v0.3.0a216", "v0.3.0rc1"]), "v0.3.0a216")

    def test_rehearsal_upgrades_from_the_last_stable_the_previous_rc_and_recent_published_builds(self):
        known = releases(["v0.3.0a216", "v0.3.0rc1", "v0.3.0", "v0.4.0.dev1", "v0.4.0rc1", "v0.4.0rc2"])
        self.assertEqual(rehearsal_baselines("v0.4.0rc3", known), ["0.3.0a216", "0.3.0", "0.4.0.dev1", "0.4.0rc2"])
        self.assertEqual(rehearsal_baselines("v0.4.0rc3", known, alphas=0), ["0.3.0", "0.4.0rc2"])
        # The first rc: the latest five *published* alphas (a213 is a tag whose publication failed).
        alphas = releases([f"v0.3.0a{n}" for n in range(205, 217)])
        published = {f"v0.3.0a{n}" for n in range(205, 217)} - {"v0.3.0a213"}
        self.assertEqual(
            rehearsal_baselines("v0.3.0rc1", alphas, published=published),
            ["0.3.0a211", "0.3.0a212", "0.3.0a214", "0.3.0a215", "0.3.0a216"],
        )

    def test_build_compares_the_tag_base_with_pyproject(self):
        self.assertEqual(release_base("v0.3.0a12"), "0.3.0")
        self.assertEqual(release_base("v10.20.30rc1"), "10.20.30")
        self.assertEqual(release_base("v0.4.0.dev3"), "0.4.0")
        self.assertEqual(release_base("v0.3.0"), "0.3.0")


class PlanTest(unittest.TestCase):
    """The plan against a real repository: tags, ancestry and pyproject.toml at the commit."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.commits = 0
        self.repo = Path(self._directory.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")

    def tearDown(self):
        self._directory.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self, version: str) -> str:
        (self.repo / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n')
        self.commits += 1
        (self.repo / "change").write_text(str(self.commits))
        self.git("add", ".")
        self.git("commit", "-q", "-m", version)
        return self.git("rev-parse", "HEAD")

    def test_rc_then_stable_promotion_then_dev(self):
        first = self.commit("0.3.0")
        self.git("tag", "v0.3.0a216", first)
        rc = plan(self.repo, first, channel="rc")
        self.assertEqual((rc["tag"], rc["prerelease"], rc["baselines"]), ("v0.3.0rc1", "true", "0.3.0a216"))
        self.git("tag", "v0.3.0rc1", first)
        self.assertEqual(plan(self.repo, first, channel="rc", skip_unchanged=True)["skip"], "true")
        with self.assertRaisesRegex(ReleaseRefused, "already released"):
            plan(self.repo, first, channel="rc")
        # main moves on: the Release PR for rc1 sets 0.4.0, so on-demand builds become 0.4.0.devN.
        head = self.commit("0.4.0")
        self.assertEqual(plan(self.repo, head, channel="alpha")["tag"], "v0.4.0.dev1")
        stable = plan(self.repo, head, channel="stable", rc_tag="v0.3.0rc1")
        self.assertEqual(
            (stable["tag"], stable["commit"], stable["prerelease"], stable["promoted_from"]),
            ("v0.3.0", first, "false", "v0.3.0rc1"),
        )
        self.git("tag", "v0.3.0", first)
        with self.assertRaisesRegex(ReleaseRefused, "already released"):
            plan(self.repo, head, channel="stable", rc_tag="v0.3.0rc1")
        self.assertEqual(plan(self.repo, head, channel="rc")["baselines"], "0.3.0a216 0.3.0rc1 0.3.0")

    def test_stable_needs_an_existing_rc_on_the_branch(self):
        first = self.commit("0.3.0")
        for rc_tag in (None, "v0.3.0a1", "v0.3.0rc9"):
            with self.subTest(rc_tag=rc_tag), self.assertRaises(ReleaseRefused):
                plan(self.repo, first, channel="stable", rc_tag=rc_tag)
        self.git("checkout", "-q", "-b", "side")
        side = self.commit("0.3.0")
        self.git("tag", "v0.3.0rc1", side)
        self.git("checkout", "-q", "main")
        with self.assertRaisesRegex(ReleaseRefused, "not on refs/heads/main"):
            plan(self.repo, first, channel="stable", rc_tag="v0.3.0rc1")

    def test_numbering_continues_above_the_legacy_ledger_after_the_repository_moved(self):
        # The new repository has the legacy main's commits but none of its tags; the ledger lists those releases.
        legacy_rc = self.commit("0.18.0")
        ledger = self.repo / "release-history" / "legacy-releases.json"
        ledger.parent.mkdir()
        entries = [
            {"tag": "v0.17.0", "repository": "o/legacy", "commit": "1" * 40},
            {"tag": "v0.18.0.dev5", "repository": "o/legacy", "commit": "2" * 40},
            {"tag": "v0.18.0rc2", "repository": "o/interim", "commit": legacy_rc},
        ]
        ledger.write_text(json.dumps({"releases": entries}))
        with self.assertRaisesRegex(ReleaseRefused, r"already released as v0\.18\.0rc2"):
            plan(self.repo, legacy_rc, channel="rc")
        with self.assertRaisesRegex(ReleaseRefused, "legacy release"):
            plan(self.repo, legacy_rc, channel="stable", rc_tag="v0.18.0rc2")
        head = self.commit("0.18.0")
        rc = plan(self.repo, head, channel="rc", published=set())
        self.assertEqual((rc["tag"], rc["baselines"]), ("v0.18.0rc3", "0.17.0 0.18.0.dev5 0.18.0rc2"))
        bad = {"tag": "v0.18.0rc2", "repository": "o/interim", "commit": "x"}
        ledger.write_text(json.dumps({"releases": [bad]}))
        with self.assertRaisesRegex(ReleaseRefused, "not a full commit SHA"):
            plan(self.repo, head, channel="rc")
        ledger.write_text(json.dumps({"releases": [{"tag": "v0.18.0rc2", "commit": legacy_rc}]}))
        with self.assertRaisesRegex(ReleaseRefused, "must name the repository of v0.18.0rc2"):
            plan(self.repo, head, channel="rc")

    def test_patch_rc_on_a_release_branch(self):
        first = self.commit("0.3.0")
        self.git("tag", "v0.3.0rc1", first)
        self.git("tag", "v0.3.0", first)
        self.git("checkout", "-q", "-b", "release/0.3")
        fix = self.commit("0.3.1")
        rc = plan(self.repo, fix, channel="rc", ref="refs/heads/release/0.3")
        self.assertEqual((rc["tag"], rc["baselines"]), ("v0.3.1rc1", "0.3.0rc1 0.3.0"))
        with self.assertRaisesRegex(ReleaseRefused, "patch branch"):
            plan(self.repo, fix, channel="alpha", ref="refs/heads/release/0.3")
