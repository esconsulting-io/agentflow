"""Historical provider exclusions retain their stored report meaning."""

from scripts.eval.provider_unavailable import normalize_verdict


def test_normalize_verdict_legacy_primary_failure() -> None:
    assert normalize_verdict(passed=False, primary_failure="provider_unavailable") == "excluded"
    assert normalize_verdict(passed=True, primary_failure="provider_unavailable") == "pass"
    assert normalize_verdict(passed=True, primary_failure="none") == "pass"


def test_normalize_verdict_ignores_default_fail_when_passed() -> None:
    assert normalize_verdict(passed=True, primary_failure="none", verdict="fail") == "pass"
