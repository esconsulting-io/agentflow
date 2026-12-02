"""Release numbers come from existing tags, never from a person, and one commit never ships twice."""

import unittest

from scripts.build_alpha import alpha_base
from scripts.release.next_version import ReleaseRefused, base_version, next_alpha_tag, refuse_released_commit


class NextVersionTest(unittest.TestCase):
    def test_next_alpha_is_one_more_than_the_highest_on_the_same_base(self):
        tags = ["v0.3.0a9", "v0.3.0a197", "v0.3.0a12", "v0.2.0a400", "v0.3.0rc1", "archive/main-2026-11", "v0.3.0a01"]
        self.assertEqual(next_alpha_tag("0.3.0", tags), "v0.3.0a198")
        self.assertEqual(next_alpha_tag("0.4.0", tags), "v0.4.0a1")

    def test_a_commit_with_a_release_tag_is_refused(self):
        with self.assertRaisesRegex(ReleaseRefused, "already released as v0.3.0a197"):
            refuse_released_commit("abc", ["v0.3.0a197", "archive/main-2026-11"])
        refuse_released_commit("abc", ["archive/main-2026-11", "preview-x"])

    def test_pyproject_must_hold_a_plain_base_version(self):
        self.assertEqual(base_version('[project]\nversion = "0.3.0"\n'), "0.3.0")
        for version in ("0.3.0a1", "0.3", "0.3.0.dev1"):
            with self.subTest(version=version), self.assertRaises(ReleaseRefused):
                base_version(f'[project]\nversion = "{version}"\n')

    def test_build_compares_the_tag_base_with_pyproject(self):
        self.assertEqual(alpha_base("v0.3.0a12"), "0.3.0")
        self.assertEqual(alpha_base("v10.20.30a1"), "10.20.30")
