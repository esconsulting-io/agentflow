"""The populated rehearsal: what counts as a completed seeded turn, lost data, and how the verdict reads it."""

import json
import unittest
from unittest.mock import Mock, patch

from scripts.release.populate import (
    Api,
    PopulateError,
    Response,
    contains,
    contains_text,
    count_key,
    counts,
    find_id,
    multipart,
    prepare_budget,
    summarize,
    turn_completed,
)
from scripts.release.rehearse import build_report, classify, compare_counts, render_summary
from tests.release.test_rehearse import evidence


def stream(*events: dict) -> str:
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


ROOT = {"call_id": "c1", "root_call_id": "c1"}
NESTED = {"call_id": "c2", "root_call_id": "c1"}
MANIFEST = {
    "agents": {"chat_agent": "main", "created": ["a1", "a2"]},
    "conversations": [{"id": f"c{n}", "user": "u", "title": "t", "turns": 3} for n in range(6)],
    "memories": [{"id": f"m{n}", "user": "u"} for n in range(6)],
    "mcp_servers": ["s1", "s2"],
    "skills": ["k1"],
    "wiki_pages": ["rehearsal/a.md", "rehearsal/b.md"],
    "question_sets": ["q1"],
    "knowledge_bases": [{"id": "kb", "files": ["a.md", "b.md"], "route": "POST /knowledge-bases"}],
    "attachments": ["f1"],
}


class SeedingTest(unittest.TestCase):
    def test_budget_enrollment_waits_for_startup_before_allowing_seeding(self):
        api = Mock(spec=Api)
        api.request.side_effect = [Response(503, None, "enrollment pending"), Response(200, {}, "{}")]
        with patch("scripts.release.populate.time.sleep"):
            prepare_budget(api)
        self.assertEqual(api.request.call_count, 2)
        api.request.assert_called_with("POST", "/admin/budget/prepare")

    def test_budget_enrollment_failure_stops_seeding(self):
        for status in (400, 403, 500, 503):
            with self.subTest(status=status):
                api = Mock(spec=Api)
                api.request.return_value = Response(status, None, "not ready")
                with (
                    patch("scripts.release.populate.time.sleep", side_effect=AssertionError("Unexpected retry")),
                    self.assertRaisesRegex(PopulateError, f"HTTP {status}"),
                ):
                    prepare_budget(api, timeout=0 if status == 503 else 60)
                api.request.assert_called_once()

    def test_only_a_successful_root_end_completes_a_turn(self):
        self.assertTrue(turn_completed(stream({"type": "end", **ROOT, "content": {"success": True}})))
        for events in (
            [{"type": "end", **NESTED, "content": {"success": True}}],
            [{"type": "error", **ROOT}, {"type": "end", **ROOT, "content": {"success": True}}],
            [{"type": "end", **ROOT, "content": {"success": False}}],
            [],
        ):
            with self.subTest(events=events):
                self.assertFalse(turn_completed(stream(*events)))

    def test_ids_are_found_in_the_object_or_one_wrapper(self):
        self.assertEqual(find_id({"id": "x"}, "id"), "x")
        self.assertEqual(find_id({"agent": {"agent_id": "y"}}, "id", "agent_id"), "y")
        with self.assertRaisesRegex(RuntimeError, "no id"):
            find_id({"items": [{"id": "z"}]}, "id")

    def test_read_back_matches_values_anywhere_in_a_body(self):
        body = {"items": [{"id": "kb", "documents": [{"source_file": "release-handbook.md"}]}]}
        self.assertTrue(contains(body, "kb"))
        self.assertFalse(contains(body, "k"))
        self.assertTrue(contains_text(body, "handbook"))
        self.assertEqual(count_key({"items": [{"document_id": "a"}, {"document_id": "b"}]}, "document_id"), 2)

    def test_multipart_carries_fields_and_files(self):
        body, content_type = multipart({"name": "KB"}, [("files", "a.md", b"# A\n")])
        boundary = content_type.split("boundary=")[1]
        self.assertIn(b'name="name"\r\n\r\nKB\r\n', body)
        self.assertIn(b'filename="a.md"', body)
        self.assertTrue(body.endswith(f"--{boundary}--\r\n".encode()))

    def test_counts_and_summary_name_what_was_seeded(self):
        seeded = counts(MANIFEST, storage=True)
        self.assertEqual((seeded["conversations"], seeded["chat_turns"], seeded["kb_files"]), (6, 18, 2))
        self.assertIn("6 conversations (18 turns)", summarize(seeded))
        self.assertIn("1 KB (2 files)", summarize(seeded))
        self.assertIn("no object storage", summarize(counts(MANIFEST | {"knowledge_bases": []}, storage=False)))


class VerdictTest(unittest.TestCase):
    def test_lost_rows_and_dropped_tables_are_reported(self):
        changes = compare_counts({"conversations": 6, "memories": 6, "old": 2}, {"conversations": 6, "memories": 4})
        self.assertEqual(changes, {"tables_with_fewer_rows": {"memories": [6, 4]}, "dropped_tables": {"old": 2}})

    def test_unreadable_seeded_data_fails_and_fewer_rows_is_risky(self):
        lost = evidence("0.3.0a216") | {"data_check": "failed", "data_problems": ["memory m1: not found"]}
        self.assertEqual(classify([lost])["result"], "failed")
        shrunk = evidence("0.3.0a216") | {"row_changes": {"tables_with_fewer_rows": {"memories": [6, 4]}}}
        self.assertEqual(classify([shrunk]), {"result": "passed", "migration_risky": True})
        clean = evidence("0.3.0a216") | {"data_check": "passed", "row_changes": {"tables_with_fewer_rows": {}}}
        self.assertEqual(classify([clean]), {"result": "passed", "migration_risky": False})

    def test_summary_shows_the_seeded_data(self):
        row = evidence("0.3.0a216") | {"seeded": counts(MANIFEST, storage=True), "data_check": "passed"}
        summary = render_summary(build_report({"version": "0.3.0rc1", "head": "0444_b"}, [row]))
        self.assertIn("3 users, 2 agents, 6 conversations (18 turns)", summary)
        self.assertIn("| passed | passed | yes |", summary)
