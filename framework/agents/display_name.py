"""Display-name resolver — single source of truth for agent/tool labels.

API responses, SSE events, and timeline metadata MUST expose only the
server-resolved ``display_name``. The decorator ``label=...`` is the
code-time default; the per-tenant JSONB column
``tenant_config.agent_display_names`` lets admins override per agent.

Resolution order for agents (highest priority first):
    1. tenant override (``tenant_config.agent_display_names[name]``)
    2. decorator label (``cls._agent_label`` / ``self.label``)
    3. humanized agent name (split camelCase + " Agent" suffix)

Resolution order for tools (no tenant override yet):
    1. decorator label (``tool.label``)
    2. humanized snake_case name → Title Case

The helper returns synchronous results for the pure name/label inputs;
the tenant-override read is async because the tenant config service is
async. Callers that already hold the override (e.g. batch endpoints that
fetched the full override map once) should pass it in via ``tenant_override``.
"""

from __future__ import annotations

import re

AGENT_SUFFIX = " Agent"
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEPARATOR_RUN = re.compile(r"[\s_\-]+")


def humanize_identifier(name: str) -> str:
    """Insert spaces at camelCase boundaries; collapse underscores/hyphens/runs.

    ``"DataCloudAgent"`` → ``"Data Cloud Agent"``; ``"records_agent"`` →
    ``"records agent"``. Returns ``""`` when ``name`` is empty/whitespace.
    Preserves brand casing (``"DataCloud"`` stays ``"DataCloud"``) because
    the camelCase boundary is the only split signal — we do NOT title-case
    or otherwise mangle the input.
    """
    stripped = (name or "").strip()
    if not stripped:
        return ""
    with_spaces = _CAMEL_BOUNDARY.sub(" ", stripped)
    return _SEPARATOR_RUN.sub(" ", with_spaces).strip()


def _ensure_agent_suffix(value: str) -> str:
    """Append ``" Agent"`` unless the value already ends with it (case-insensitive)."""
    candidate = value.strip()
    if not candidate:
        return ""
    if candidate.lower().endswith(AGENT_SUFFIX.lower()):
        return candidate
    return f"{candidate}{AGENT_SUFFIX}"


async def resolve_agent_display_name(
    *,
    name: str,
    decorator_label: str | None,
    tenant_override: str | None,
) -> str:
    """Resolve the canonical agent display name. Always returns non-empty.

    The result is suffix-normalized: an admin that types ``"Atlas"`` gets
    ``"Atlas Agent"``; an admin that types ``"Atlas Agent"`` gets it back
    verbatim. This keeps the surface predictable for the SPA — every agent
    label ends in " Agent" regardless of source.
    """
    if tenant_override and tenant_override.strip():
        return _ensure_agent_suffix(tenant_override.strip())
    if decorator_label and decorator_label.strip():
        return _ensure_agent_suffix(decorator_label.strip())
    return _ensure_agent_suffix(humanize_identifier(name))


async def resolve_tool_display_name(
    *,
    name: str,
    decorator_label: str | None,
) -> str:
    """Resolve a tool's display name.

    No tenant override (tools are not customer-renamable today). No
    " Agent" suffix. Snake-case tool names humanize to Title Case so
    ``"search_records"`` → ``"Search Records"``.
    """
    if decorator_label and decorator_label.strip():
        return decorator_label.strip()
    stripped = (name or "").strip()
    if not stripped:
        return ""
    return " ".join(word.capitalize() for word in _SEPARATOR_RUN.split(stripped) if word)
