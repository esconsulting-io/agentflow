"""Validate hostnames a sandbox tool may reach."""

from __future__ import annotations

import re

MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS = 10
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# The final label is alphabetic or an IDNA A-label, so IP literals never match.
_HOSTNAME_RE = re.compile(rf"^(?=.{{1,253}}$)(?:{_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,59}})$")


def validate_sandbox_network_allowlist(
    hosts: list[str],
    *,
    field_name: str = "network_allowlist",
) -> list[str]:
    """Validate sandbox network hostnames and return them lowercased and de-duplicated.

    Entries are bare DNS hostnames. URLs (a scheme, port, or path), wildcards,
    localhost, IP literals, and trailing-dot names are rejected rather than
    rewritten. The host limit applies after de-duplication.
    """
    normalized: list[str] = []
    for host in hosts:
        if not isinstance(host, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        if not host:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if host != host.strip():
            raise ValueError(f"'{field_name}' entries cannot include leading or trailing whitespace")
        if "://" in host or "/" in host or ":" in host:
            raise ValueError(f"'{field_name}' entries must be hostnames, not URLs: {host!r}")
        cleaned = host.lower()
        if cleaned in {"localhost", "*"} or not _HOSTNAME_RE.fullmatch(cleaned):
            raise ValueError(f"'{field_name}' has invalid host {host!r}")
        normalized.append(cleaned)

    unique = list(dict.fromkeys(normalized))
    if len(unique) > MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS:
        raise ValueError(f"'{field_name}' cannot contain more than {MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS} entries")
    return unique


__all__ = [
    "MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS",
    "validate_sandbox_network_allowlist",
]
