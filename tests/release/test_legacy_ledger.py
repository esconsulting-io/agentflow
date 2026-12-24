"""The release ledger records, for each release from an earlier repository, the repository it lives in."""

import argparse
import unittest

from scripts.release.legacy_ledger import build, ledger, parse_source


def release(tag: str, published_at: str) -> dict:
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": True,
        "published_at": published_at,
        "assets": [{"name": "core-release.json", "digest": "sha256:" + "a" * 64}],
    }


class LegacyLedgerTest(unittest.TestCase):
    def entries(self, tag: str, published_at: str, *, repository: str) -> list[dict]:
        commit, tree = "c" * 40, "t" * 40
        return build([release(tag, published_at)], {tag: commit}, {commit: tree}, {tree: commit}, repository=repository)

    def test_sources_merge_oldest_first_with_the_repository_each_release_is_recorded_in(self):
        read, recorded = parse_source("o/agentflow=o/agentflow-interim")
        self.assertEqual((read, recorded), ("o/agentflow", "o/agentflow-interim"))
        self.assertEqual(parse_source("o/agentflow-legacy"), ("o/agentflow-legacy", "o/agentflow-legacy"))
        document = ledger(
            self.entries("v0.19.0rc1", "2026-12-23T17:00:00Z", repository=recorded)
            + self.entries("v0.18.0rc2", "2026-12-23T03:00:00Z", repository="o/agentflow-legacy")
        )
        self.assertEqual(
            [(entry["tag"], entry["repository"]) for entry in document["releases"]],
            [("v0.18.0rc2", "o/agentflow-legacy"), ("v0.19.0rc1", "o/agentflow-interim")],
        )

    def test_a_tag_published_in_two_sources_is_refused(self):
        with self.assertRaisesRegex(ValueError, "v0.18.0rc3 is published in both o/a and o/b"):
            ledger(
                self.entries("v0.18.0rc3", "2026-12-23T13:00:00Z", repository="o/a")
                + self.entries("v0.18.0rc3", "2026-12-23T13:00:00Z", repository="o/b")
            )

    def test_a_source_that_is_not_owner_name_is_refused(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_source("agentflow=o/agentflow-interim")


if __name__ == "__main__":
    unittest.main()
