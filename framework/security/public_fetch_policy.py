"""Trusted, installation-owned identity and access policy for public HTTP hosts."""

from collections.abc import Awaitable, Callable, Mapping
import re
from typing import Literal
from urllib.parse import urlsplit


class PublicFetchPolicyError(RuntimeError):
    """A host's access policy refused this page before any HTTP request."""

    def __init__(self, code: Literal["RATE_LIMITED", "FETCH_UNAVAILABLE"], message: str, *, retryable: bool) -> None:
        if code not in {"RATE_LIMITED", "FETCH_UNAVAILABLE"} or type(retryable) is not bool:
            raise ValueError("Invalid public-fetch policy failure")
        super().__init__(message)
        self.code = code
        self.retryable = retryable


# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_policies: dict[str, tuple[str, Callable[[], Awaitable[None]] | None]] = {}


def register_public_fetch_policy(
    domain: str, *, user_agent: str, before_request: Callable[[], Awaitable[None]] | None = None
) -> None:
    """Register one trusted domain and its subdomains; overlapping registrations are invalid."""
    if not isinstance(domain, str) or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]+", domain):
        raise ValueError("Public-fetch policy requires a canonical lowercase DNS domain")
    if not isinstance(user_agent, str) or not user_agent.strip() or "\r" in user_agent or "\n" in user_agent:
        raise ValueError("Public-fetch User-Agent must be a nonempty single line")
    if before_request is not None and not callable(before_request):
        raise ValueError("Public-fetch before_request must be callable")
    if any(domain == other or domain.endswith("." + other) or other.endswith("." + domain) for other in _policies):
        raise ValueError(f"Public-fetch policy overlaps an existing domain: {domain}")
    _policies[domain] = (user_agent, before_request)


async def public_fetch_headers(url: str, headers: Mapping[str, str] | None) -> dict[str, str]:
    """Resolve policy afresh for one already-validated redirect hop."""
    host = urlsplit(url).hostname
    result = dict(headers) if headers is not None else {}
    for domain, (user_agent, before_request) in _policies.items():
        if host == domain or (host is not None and host.endswith("." + domain)):
            if before_request is not None:
                await before_request()
            result = {key: value for key, value in result.items() if key.lower() != "user-agent"}
            result["User-Agent"] = user_agent
            break
    return result


def snapshot_public_fetch_policies() -> dict[str, tuple[str, Callable[[], Awaitable[None]] | None]]:
    return dict(_policies)


def restore_public_fetch_policies(snapshot: Mapping[str, tuple[str, Callable[[], Awaitable[None]] | None]]) -> None:
    _policies.clear()
    _policies.update(snapshot)
