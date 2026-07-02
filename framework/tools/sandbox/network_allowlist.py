"""Validate hostnames allowed through the Deno sandbox fetch shim."""

from __future__ import annotations

import re

MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS = 10
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?!-)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def validate_sandbox_network_allowlist(
    hosts: list[str],
    *,
    field_name: str = "network_allowlist",
    max_hosts: int = MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS,
) -> list[str]:
    """Validate and normalize sandbox ``--allow-net`` host entries.

    Rejects wildcards, localhost, numeric/private-looking hosts, URLs with
    paths, and hostnames that do not look like public DNS names.
    """
    if len(hosts) > max_hosts:
        raise ValueError(f"'{field_name}' cannot contain more than {max_hosts} entries")

    normalized: list[str] = []
    for host in hosts:
        if not isinstance(host, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        if not host:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if host != host.strip():
            raise ValueError(f"'{field_name}' entries cannot include leading or trailing whitespace")

        cleaned = host.strip().lower().removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        if not cleaned or cleaned in {"localhost", "*"} or cleaned[0].isdigit():
            raise ValueError(f"'{field_name}' has invalid host {host!r}")
        if not _HOSTNAME_RE.fullmatch(cleaned):
            raise ValueError(f"'{field_name}' has invalid host {host!r}")
        normalized.append(cleaned)

    return list(dict.fromkeys(normalized))


__all__ = [
    "MAX_SANDBOX_NETWORK_ALLOWLIST_HOSTS",
    "validate_sandbox_network_allowlist",
]
