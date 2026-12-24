"""A stable release is only ever a qualified rc, and the proof travels with the release."""

from datetime import UTC, datetime
import hashlib
import json
import unittest

from scripts.release.evidence import (
    PromotionRefused,
    assemble,
    check_promotion,
    parse_tag_message,
    tag_message,
    working_days,
)

RC_COMMIT = "c" * 40
MONDAY = "2026-12-07T13:00:00Z"


def _evidence(rehearsal: str = "passed", e2e: str = "passed") -> bytes:
    record = assemble(
        tag="v0.3.0rc1",
        commit=RC_COMMIT,
        channel="rc",
        rehearsal={"result": rehearsal, "migration_risky": False, "baselines": []},
        e2e=e2e,
        e2e_run="https://github.com/esconsulting-io/agentflow/actions/runs/1",
        promotion=None,
        cut_run="https://github.com/esconsulting-io/agentflow/actions/runs/2",
    )
    return json.dumps(record).encode()


def _check(evidence: bytes, *, now: str = "2026-12-08T13:00:00Z", **overrides) -> dict:
    release = {"tag_name": "v0.3.0rc1", "draft": False, "immutable": True, "published_at": MONDAY}
    manifest = {
        "schema_version": 2,
        "tag": "v0.3.0rc1",
        "source_sha": RC_COMMIT,
        "files": {"release-evidence.json": hashlib.sha256(evidence).hexdigest()},
    }
    arguments = {
        "rc_tag": "v0.3.0rc1",
        "release": release,
        "manifest": manifest,
        "evidence_bytes": evidence,
        "tag_commit": RC_COMMIT,
        "soak_evidence": "https://github.com/example-org/reference-deployment/actions/runs/123",
        "approved_by": "Ghvstcode",
        "now": datetime.fromisoformat(now.replace("Z", "+00:00")),
    }
    arguments.update(overrides)
    return check_promotion(**arguments)


class EvidenceTest(unittest.TestCase):
    def test_a_qualified_rc_promotes_and_the_record_names_its_proof(self):
        record = _check(_evidence())
        self.assertEqual(record["rc_commit"], RC_COMMIT)
        self.assertEqual((record["rc_rehearsal"], record["rc_e2e"]), ("passed", "passed"))
        self.assertEqual(record["working_days_since_rc"], 1.0)
        self.assertEqual(record["approved_by"], "Ghvstcode")

    def test_an_rc_without_passed_rehearsal_and_e2e_never_promotes(self):
        for rehearsal, e2e, reason in (
            ("failed", "passed", "rehearsal"),
            ("passed", "not-wired", "full e2e"),
            ("passed", "failed", "full e2e"),
        ):
            with self.subTest(e2e=e2e, rehearsal=rehearsal), self.assertRaisesRegex(PromotionRefused, reason):
                _check(_evidence(rehearsal, e2e))

    def test_one_working_day_on_dev_next(self):
        with self.assertRaisesRegex(PromotionRefused, "0.5 working days"):
            _check(_evidence(), now="2026-12-08T01:00:00Z")
        friday = datetime(2026, 12, 11, 13, tzinfo=UTC)
        self.assertEqual(working_days(friday, datetime(2026, 12, 14, 13, tzinfo=UTC)), 1.0)
        self.assertEqual(working_days(friday, datetime(2026, 12, 16, 13, tzinfo=UTC)), 3.0)
        self.assertEqual(working_days(datetime(2026, 12, 12, tzinfo=UTC), datetime(2026, 12, 14, tzinfo=UTC)), 0.0)
        with self.assertRaisesRegex(PromotionRefused, "soak evidence"):
            _check(_evidence(), soak_evidence="ran fine")

    def test_the_evidence_must_be_the_published_bytes_of_that_rc(self):
        evidence = _evidence()
        with self.assertRaisesRegex(PromotionRefused, "does not match its manifest"):
            _check(evidence, evidence_bytes=evidence + b" ")
        with self.assertRaisesRegex(PromotionRefused, "tag and commit"):
            _check(evidence, tag_commit="d" * 40)
        for release in ({"draft": True}, {"immutable": False}):
            with self.subTest(release=release), self.assertRaisesRegex(PromotionRefused, "immutable"):
                base = {"tag_name": "v0.3.0rc1", "draft": False, "immutable": True, "published_at": MONDAY}
                _check(evidence, release=base | release)
        with self.assertRaisesRegex(PromotionRefused, "not a release candidate"):
            _check(evidence, rc_tag="v0.3.0a216")

    def test_rc_and_stable_cuts_must_carry_their_proof(self):
        with self.assertRaisesRegex(ValueError, "rehearsal"):
            assemble(
                tag="v0.3.0rc1",
                commit=RC_COMMIT,
                channel="rc",
                rehearsal=None,
                e2e="passed",
                e2e_run=None,
                promotion=None,
                cut_run=None,
            )
        with self.assertRaisesRegex(ValueError, "promotion"):
            assemble(
                tag="v0.3.0",
                commit=RC_COMMIT,
                channel="stable",
                rehearsal={"result": "passed"},
                e2e="passed",
                e2e_run=None,
                promotion=None,
                cut_run=None,
            )
        alpha = assemble(
            tag="v0.3.0a217",
            commit=RC_COMMIT,
            channel="alpha",
            rehearsal=None,
            e2e="not-wired",
            e2e_run=None,
            promotion=None,
            cut_run=None,
        )
        self.assertEqual(alpha["rehearsal"], {"result": "not-run"})

    def test_the_tag_message_round_trips(self):
        evidence = json.loads(_evidence())
        self.assertEqual(parse_tag_message(tag_message(evidence)), evidence)
        with self.assertRaisesRegex(ValueError, "no release evidence"):
            parse_tag_message("v0.3.0a216\n")
