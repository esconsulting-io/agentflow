"""
CRM context blocks — user/org context and field mappings via GraphQL.

All data sourced from the core API; agentflow is CRM-agnostic.
"""

from __future__ import annotations

import asyncio
from typing import Any

from config.settings import MASTER_AGENT_NAME
from framework.context.engine import context_block
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()


def _safe_str(value: Any) -> str:
    try:
        return "" if value is None else str(value)
    except Exception:
        return ""


_ME_QUERY = """\
query Me {
  me { userId email title department }
}"""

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

_BOOK_OVERVIEW_QUERY = """\
query GetBookOverview($scope: String) {
  getBookOverview(scope: $scope) {
    totalAccounts
    totalRevenue
    healthDistribution { label count }
    renewingThisQuarter
    newThisQuarter
  }
}"""

_MAPPINGS_QUERY = """\
query GetMappings {
  mappings { uuid fieldObject fieldName fieldLocator }
}"""


async def _fetch_crm_user_context_data() -> dict[str, Any] | None:
    """Fetch user/org context entirely via GraphQL."""
    from framework.context.tool_context import get_bearer_token
    from tools.graphql.client_singleton import get_graphql_client

    bearer = get_bearer_token()
    gql = await get_graphql_client()
    if gql is None:
        return None

    me_data = await gql.execute("Me", _ME_QUERY, bearer_token_override=bearer)
    me = (me_data or {}).get("me") if isinstance(me_data, dict) else None
    if not isinstance(me, dict) or not _safe_str(me.get("userId")).strip():
        return None
    user_id = _safe_str(me.get("userId")).strip()

    integrations_data = await gql.execute("Integrations", _INTEGRATIONS_QUERY, bearer_token_override=bearer)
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

    hierarchy_task = gql.execute("GetRepHierarchy", _REP_HIERARCHY_QUERY, bearer_token_override=bearer)
    fiscal_task = gql.execute("GetAllFiscalQuarters", _FISCAL_QUARTERS_QUERY, bearer_token_override=bearer)

    hierarchy_data, fiscal = await asyncio.gather(hierarchy_task, fiscal_task)

    rep_h = (hierarchy_data or {}).get("getRepHierarchy") if isinstance(hierarchy_data, dict) else None
    reps = rep_h.get("reps") if isinstance(rep_h, dict) else None
    tree = rep_h.get("tree") if isinstance(rep_h, dict) else None

    direct_report_ids: list[str] = []
    if isinstance(tree, dict):
        maybe = tree.get(user_id)
        if isinstance(maybe, list):
            direct_report_ids = [_safe_str(x) for x in maybe if _safe_str(x).strip()]

    q_list = (fiscal or {}).get("getAllFiscalQuarters") if isinstance(fiscal, dict) else None
    is_manager = bool(direct_report_ids)

    my_book = await _fetch_book_overview(gql, bearer, "self")
    team_book: dict[str, Any] | None = None
    if is_manager:
        team_book = await _fetch_book_overview(gql, bearer, "all")

    return {
        "me": me,
        "crm_user_id": crm_user_id,
        "is_manager": is_manager,
        "direct_report_ids": direct_report_ids,
        "reps": reps,
        "fiscal_quarters": q_list,
        "my_book": my_book,
        "team_book": team_book,
    }


async def _fetch_book_overview(gql, bearer: str | None, scope: str) -> dict[str, Any] | None:
    try:
        data = await gql.execute(
            "GetBookOverview", _BOOK_OVERVIEW_QUERY,
            variables={"scope": scope}, bearer_token_override=bearer,
        )
        return (data or {}).get("getBookOverview")
    except Exception as e:
        logger.warning("Failed to fetch book overview (scope=%s): %s", scope, e)
        return None


def _render_book_lines(book: dict[str, Any], indent: str = "  ") -> list[str]:
    """Render a book overview into prompt lines."""
    lines: list[str] = []

    total = book.get("totalAccounts", 0)
    lines.append(f"{indent}total_accounts: {total}")

    revenue = book.get("totalRevenue")
    if revenue is not None:
        lines.append(f"{indent}total_revenue: ${revenue:,.0f}")

    health = book.get("healthDistribution", [])
    if health:
        parts = [f"{h['label']}={h['count']}" for h in health if isinstance(h, dict)]
        if parts:
            lines.append(f"{indent}health: {', '.join(parts)}")

    renewing = book.get("renewingThisQuarter", 0)
    if renewing:
        lines.append(f"{indent}renewing_this_quarter: {renewing}")

    new_q = book.get("newThisQuarter", 0)
    if new_q:
        lines.append(f"{indent}new_this_quarter: {new_q}")

    return lines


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

    my_book = data.get("my_book")
    if isinstance(my_book, dict):
        lines.append("  book_overview:")
        lines.extend(_render_book_lines(my_book, indent="    "))

    is_manager = data.get("is_manager", False)
    direct_report_ids = data.get("direct_report_ids", [])
    lines.append("  rep_hierarchy:")
    lines.append(f"    role: {'manager' if is_manager else 'ic'}")

    if direct_report_ids:
        lines.append(f"    direct_reports: {len(direct_report_ids)}")
        team_book = data.get("team_book")
        if isinstance(team_book, dict):
            lines.append("    team_book_overview:")
            lines.extend(_render_book_lines(team_book, indent="      "))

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


@context_block(
    agent=[MASTER_AGENT_NAME, "SalesforceAgent", "RecordsAgent"],
    name="crm_context",
)
async def build_crm_context_block() -> str:
    """User's CRM profile, book of business, rep hierarchy, fiscal quarters."""
    try:
        data = await _fetch_crm_user_context_data()
        if data is None:
            return ""

        lines: list[str] = ["<crm_context>"]
        if data.get("crm_user_id"):
            lines.append(f"  crm_user_id: {data['crm_user_id']}")
        lines.extend(_render_user_context_lines(data))
        lines.append("</crm_context>")

        if len(lines) <= 2:
            return ""
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build CRM context block: %s", e)
        return ""


@context_block(
    agent=["SalesforceAgent", "RecordsAgent"],
    name="crm_field_mappings",
)
async def build_crm_field_mappings_block() -> str:
    """CRM field schema and object-to-field mappings."""
    try:
        data = await execute_graphql("GetMappings", _MAPPINGS_QUERY, tool_name="crm_field_mappings")
        items = (data or {}).get("mappings", [])
        if not items:
            return ""

        normalized: dict[str, dict[str, str]] = {}
        for item in items:
            obj = item.get("fieldObject")
            fname = item.get("fieldName")
            loc = item.get("fieldLocator")
            if not obj or not fname or loc is None:
                continue
            normalized.setdefault(obj, {})[fname] = str(loc)

        if not normalized:
            return ""

        lines: list[str] = ["<crm_field_mappings>"]
        for obj_name, field_map in normalized.items():
            if not field_map:
                continue
            lines.append(f"  {obj_name}:")
            for field_name, locator in field_map.items():
                if locator.strip():
                    lines.append(f"    {field_name}: {locator.strip()}")
        lines.append("</crm_field_mappings>")
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build CRM field mappings block: %s", e)
        return ""
