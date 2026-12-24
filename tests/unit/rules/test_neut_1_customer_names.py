import json
from pathlib import Path

from rules import neut_1_customer_names as rule
from rules.engine.repo import Repo

ROOT = Path(__file__).resolve().parents[3]
HASHES = frozenset({rule.name_hash("acmecorp")})
LENGTHS = (len("acmecorp"),)


def test_name_matches_at_the_start_of_any_letter_run() -> None:
    text = "\n".join(
        [
            "token = ACMECORP_TOKEN",
            '"acmecorp_persisted": True',
            "repo = AcmecorpUS/extensions",
            "Acme Corp and acmecorporation",
            "notacmecorp stays clean",
            "tool = searchAcmecorpEmails",
        ]
    )

    hits = rule.find_hits(text, HASHES, LENGTHS)

    assert hits == [
        (1, "ACMECORP"),
        (2, "acmecorp"),
        (3, "AcmecorpUS"),
        (4, "acmecorporation"),
        (6, "searchAcmecorpEmails"),
    ]


def test_every_baselined_file_has_a_reviewed_reason_and_no_reason_is_stale() -> None:
    baseline = json.loads((ROOT / "verification/rules_baseline.json").read_text(encoding="utf-8"))["rules"]

    assert set(baseline.get(rule.RULE.id, {})) == set(rule.REASONS)
    assert all(reason.strip() for reason in rule.REASONS.values())


def test_only_migration_history_is_exempt() -> None:
    repo = Repo(ROOT)
    listed = {path for path in repo.git("ls-files", "-z").split("\0") if path}

    exempt = listed - set(rule.scoped_files(repo))

    assert exempt
    assert {path for path in exempt if not path.startswith("agentflow_core/migrations/versions/")} == set()
