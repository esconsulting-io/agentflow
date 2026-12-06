from scripts import check_customer_names as gate

HASHES = frozenset({gate.name_hash("acmecorp")})
LENGTHS = (len("acmecorp"),)


def test_name_matches_at_the_start_of_any_letter_run() -> None:
    text = "\n".join(
        [
            "token = ACMECORP_TOKEN",
            '"acmecorp_persisted": True',
            "repo = AcmecorpUS/extensions",
            "Acme Corp and acmecorporation",
            "notacmecorp stays clean",
        ]
    )

    hits = gate.find_hits(text, HASHES, LENGTHS)

    assert hits == [(1, "ACMECORP"), (2, "acmecorp"), (3, "AcmecorpUS"), (4, "acmecorporation")]


def test_gate_fails_on_growth_and_reports_shrinkable_entries() -> None:
    found = {"app/new.py": [(3, "acme")], "framework/old.py": [(1, "acme")]}
    allowlist = {"framework/old.py": {"count": 2, "reason": "x"}, "tests/gone.py": {"count": 1, "reason": "x"}}

    errors, shrinkable = gate.check(found, allowlist)

    assert [error.split(":")[0] for error in errors] == ["app/new.py"]
    assert shrinkable == ["framework/old.py: 2 -> 1", "tests/gone.py: 1 -> 0"]


def test_checked_in_lists_agree_with_the_tree() -> None:
    hashes, lengths = gate.load_denylist()
    found = gate.scan(gate.scoped_files(), gate._ROOT, hashes, lengths)
    allowlist = gate.json.loads(gate.ALLOWLIST_PATH.read_text(encoding="utf-8"))["files"]

    errors, _ = gate.check(found, allowlist)

    assert errors == []
    assert all(entry["reason"].strip() for entry in allowlist.values())
    assert not any(path.startswith(gate.EXEMPT_PREFIXES) for path in found)
