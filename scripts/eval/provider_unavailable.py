"""Read legacy stored exclusions without invoking a judge or inventing dimension scores."""

PROVIDER_UNAVAILABLE_FAILURE = "provider_unavailable"
EXCLUDED_VERDICT = "excluded"


def normalize_verdict(*, passed: bool, primary_failure: str, verdict: str | None = None) -> str:
    """Resolve a stored verdict from explicit or legacy score fields."""
    if passed:
        return "pass"
    if verdict == EXCLUDED_VERDICT or primary_failure == PROVIDER_UNAVAILABLE_FAILURE:
        return EXCLUDED_VERDICT
    if verdict in {"pass", "fail", "excluded"}:
        return verdict
    return "fail"
