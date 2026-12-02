"""The protection policy is exact: hand tags are blocked, nothing moves a release, and drift is reported."""

import copy
import unittest

from scripts.release.protection import desired_rulesets, plan


class ProtectionPolicyTest(unittest.TestCase):
    def setUp(self):
        self.desired = desired_rulesets(release_app_id=42)
        self.by_name = {ruleset["name"]: ruleset for ruleset in self.desired}

    def test_only_the_release_app_creates_release_tags_and_nobody_moves_them(self):
        tags = self.by_name["Core release tags"]
        self.assertEqual(tags["conditions"]["ref_name"]["include"], ["refs/tags/v*"])
        self.assertEqual({rule["type"] for rule in tags["rules"]}, {"creation", "update", "deletion"})
        self.assertEqual(
            tags["bypass_actors"], [{"actor_id": 42, "actor_type": "Integration", "bypass_mode": "always"}]
        )

    def test_archive_tags_can_be_created_but_never_moved(self):
        archive = self.by_name["Archive tags"]
        self.assertEqual({rule["type"] for rule in archive["rules"]}, {"update", "deletion"})
        self.assertEqual(archive["bypass_actors"], [])

    def test_main_keeps_its_existing_pull_request_bypasses(self):
        self.assertEqual(
            {(actor["actor_id"], actor["bypass_mode"]) for actor in self.by_name["main"]["bypass_actors"]},
            {(4400527, "pull_request"), (73088339, "pull_request")},
        )

    def test_missing_rulesets_are_created_and_matching_ones_are_left_alone(self):
        main = dict(
            copy.deepcopy(self.by_name["main"]),
            id=16410310,
            node_id="x",
            rules=list(reversed(self.by_name["main"]["rules"])),
        )
        changes = plan(self.desired, [main])
        self.assertEqual(
            [(action, ruleset["name"]) for action, ruleset, _ in changes],
            [("create", "Core release tags"), ("create", "Archive tags")],
        )

    def test_drift_on_an_existing_ruleset_is_an_update(self):
        drifted = dict(copy.deepcopy(self.by_name["Core release tags"]), id=7)
        drifted["rules"] = [{"type": "deletion"}]
        changes = plan(self.desired, [drifted])
        self.assertIn(("update", "Core release tags", 7), [(a, r["name"], i) for a, r, i in changes])
