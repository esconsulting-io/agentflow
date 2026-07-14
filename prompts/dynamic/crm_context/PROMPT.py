"""User's CRM profile, owned account count, rep hierarchy, fiscal quarters.

All data sourced from the core API via GraphQL; agentflow is CRM-agnostic.
"""

from __future__ import annotations

import asyncio
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.services.core_user_profile import fetch_core_user_profile

logger = get_logger()

_CRM_CONTEXT_GRAPHQL_TIMEOUT_SEC = 1.5
_CRM_CONTEXT_GRAPHQL_MAX_ATTEMPTS = 1


def _safe_str(value: Any) -> str:
    try:
        return "" if value is None else str(value)
    except (ValueError, TypeError, RuntimeError):
        return ""


_REP_HIERARCHY_QUERY = """\
query GetRepHierarchy {
  getRepHierarchy { reps tree }
}"""

_FISCAL_QUARTERS_QUERY = """\
query GetAllFiscalQuarters {
  getAllFiscalQuarters { uuid year quarter startDate endDate }
}"""

_INTEGRATIONS_QUERY = """\
query Integrations {
  integrations { uuid type isConnected identity }
}"""

_OWNED_ACCOUNTS_QUERY = """\
query GetOwnedAccounts($query: GetOwnedAccountsQuery) {
  getOwnedAccounts(query: $query) { id }
}"""


async def _fetch_crm_user_context_data() -> dict[str, Any] | None:
    """Fetch user/org context entirely via GraphQL.

    The shared Core profile lookup provides user_id for OwnedAccounts.
    All CRM enrichment queries run in a single parallel gather.
    """
    from framework.context.tool_context import get_bearer_token
    from framework.services.graphql_client import get_graphql_client

    fast_graphql_policy = {
        "timeout": _CRM_CONTEXT_GRAPHQL_TIMEOUT_SEC,
        "max_attempts": _CRM_CONTEXT_GRAPHQL_MAX_ATTEMPTS,
    }
    profile = await fetch_core_user_profile()
    if profile is None or not profile.user_id:
        return None

    bearer = get_bearer_token()
    gql = await get_graphql_client()
    if gql is None:
        return None
    user_id = profile.user_id
    me = {
        "userId": profile.user_id,
        "email": profile.email,
        "title": profile.title,
        "department": profile.department,
    }

    # return_exceptions=True so one failing query (e.g. hierarchy) doesn't
    # strip the remaining three from the context block. Each result is
    # independently guarded with isinstance checks below.
    integrations_data, hierarchy_data, fiscal, owned_accounts_data = await asyncio.gather(
        gql.execute(
            "Integrations",
            _INTEGRATIONS_QUERY,
            bearer_token_override=bearer,
            idempotent=True,
            **fast_graphql_policy,
        ),
        gql.execute(
            "GetRepHierarchy",
            _REP_HIERARCHY_QUERY,
            bearer_token_override=bearer,
            idempotent=True,
            **fast_graphql_policy,
        ),
        gql.execute(
            "GetAllFiscalQuarters",
            _FISCAL_QUARTERS_QUERY,
            bearer_token_override=bearer,
            idempotent=True,
            **fast_graphql_policy,
        ),
        gql.execute(
            "GetOwnedAccounts",
            _OWNED_ACCOUNTS_QUERY,
            variables={"query": {"userId": user_id}},
            bearer_token_override=bearer,
            idempotent=True,
            **fast_graphql_policy,
        ),
        return_exceptions=True,
    )
    for label, payload in (
        ("Integrations", integrations_data),
        ("GetRepHierarchy", hierarchy_data),
        ("GetAllFiscalQuarters", fiscal),
        ("GetOwnedAccounts", owned_accounts_data),
    ):
        if isinstance(payload, BaseException):
            logger.warning(f"CRM context query {label} failed: {payload}")

    integrations = (integrations_data or {}).get("integrations", []) if isinstance(integrations_data, dict) else []
    crm_user_id: str | None = None
    for integration in integrations:
        if not isinstance(integration, dict):
            continue
        if integration.get("type") in ("salesforce", "hubspot") and integration.get("isConnected"):
            identity = integration.get("identity")
            if isinstance(identity, dict):
                crm_user_id = _safe_str(identity.get("userId") or identity.get("user_id")).strip() or None
            break

    rep_h = (hierarchy_data or {}).get("getRepHierarchy") if isinstance(hierarchy_data, dict) else None
    reps = rep_h.get("reps") if isinstance(rep_h, dict) else None
    tree = rep_h.get("tree") if isinstance(rep_h, dict) else None

    direct_report_ids: list[str] = []
    if isinstance(tree, dict):
        maybe = tree.get(user_id)
        if isinstance(maybe, list):
            direct_report_ids = [_safe_str(x) for x in maybe if _safe_str(x).strip()]

    q_list = (fiscal or {}).get("getAllFiscalQuarters") if isinstance(fiscal, dict) else None

    accounts = owned_accounts_data.get("getOwnedAccounts") if isinstance(owned_accounts_data, dict) else None
    owned_accounts_count = len(accounts) if isinstance(accounts, list) else 0

    return {
        "me": me,
        "crm_user_id": crm_user_id,
        "owned_accounts_count": owned_accounts_count,
        "is_manager": bool(direct_report_ids),
        "direct_report_ids": direct_report_ids,
        "reps": reps,
        "fiscal_quarters": q_list,
    }


def _render_user_context_lines(data: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    me = data["me"]

    title = _safe_str(me.get("title")).strip()
    dept = _safe_str(me.get("department")).strip()
    if title or dept:
        lines.append("  <user>")
        if title:
            lines.append(f"    title: {title}")
        if dept:
            lines.append(f"    department: {dept}")
        lines.append("  </user>")

    owned_accounts_count = data.get("owned_accounts_count")
    if isinstance(owned_accounts_count, int):
        lines.append(f"  accounts_owned: {owned_accounts_count}")

    is_manager = data.get("is_manager", False)
    direct_report_ids = data.get("direct_report_ids", [])
    lines.append("  rep_hierarchy:")
    lines.append(f"    role: {'manager' if is_manager else 'ic'}")

    if direct_report_ids:
        lines.append(f"    direct_reports: {len(direct_report_ids)}")

    q_list = data.get("fiscal_quarters")
    if isinstance(q_list, list) and q_list:
        lines.append("  fiscal_quarters:")
        for q in q_list[:8]:
            if not isinstance(q, dict):
                continue
            year = q.get("year")
            quarter = q.get("quarter")
            start = q.get("startDate")
            end = q.get("endDate")
            parts = []
            if year is not None and quarter is not None:
                parts.append(f"FY{_safe_str(year)} Q{_safe_str(quarter)}")
            if start:
                parts.append(f"start: {_safe_str(start).split()[0]}")
            if end:
                parts.append(f"end: {_safe_str(end).split()[0]}")
            if parts:
                lines.append(f"    - {' | '.join(parts)}")

    return lines


@prompt_block(
    name="crm_context",
    agents=[MAIN_AGENT_NAME, "RecordsAgent"],
    configurable=True,
    ttl=1800,
    agent_cache_scope="shared",
)
async def render() -> str:
    data = await _fetch_crm_user_context_data()
    if data is None:
        raise PromptBlockEmpty()

    lines: list[str] = ["<crm_context>"]
    if data.get("crm_user_id"):
        lines.append(f"  crm_user_id: {data['crm_user_id']}")
    lines.extend(_render_user_context_lines(data))
    lines.append("</crm_context>")

    if len(lines) <= 2:
        raise PromptBlockEmpty()
    return "\n".join(lines).strip()
