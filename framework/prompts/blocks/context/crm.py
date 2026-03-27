"""
CRM-agnostic dynamic context generators for the modular prompt system.

These generators do not perform any network I/O. They only render XML
sections based on already-provided context data. Upstream code should
populate the relevant context keys (e.g., via agent additional_context).

Renamed from salesforce.py — all tag names are CRM-agnostic.
"""

from __future__ import annotations

from typing import Any


def _format_kv_lines(data: dict[str, Any], indent: int = 2) -> str:
    spaces = " " * indent
    lines: list[str] = []
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(f"{spaces}{key}:")
            nested = _format_kv_lines(value, indent=indent + 2)
            if nested:
                lines.append(nested)
        elif isinstance(value, list):
            lines.append(f"{spaces}{key}:")
            for item in value:
                if isinstance(item, (dict, list)):
                    item_str = _format_kv_lines(
                        item if isinstance(item, dict) else {"item": item},
                        indent=indent + 2,
                    )
                    if item_str:
                        lines.append(item_str)
                else:
                    lines.append(f"{spaces}  - {item}")
        else:
            lines.append(f"{spaces}{key}: {value}")
    return "\n".join(lines)


def _coerce_mappings_structure(raw: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        result: dict[str, dict[str, Any]] = {}
        for item in raw:
            try:
                obj = item.get("fieldObject") or item.get("object") or item.get("objectName")
                fname = item.get("fieldName") or item.get("name")
                floc = item.get("fieldLocator") or item.get("apiName")
                if not obj or not fname or floc is None:
                    continue
                result.setdefault(obj, {})[fname] = floc
            except Exception:
                continue
        return result
    return {}


def get_crm_mappings_context(context_data: dict[str, Any]) -> str:
    mappings = None
    if isinstance(context_data, dict):
        mappings = context_data.get("crm_mappings") or context_data.get("salesforce_mappings")
        if mappings is None and isinstance(context_data.get("additional_context"), dict):
            mappings = context_data["additional_context"].get("crm_mappings") or context_data["additional_context"].get("salesforce_mappings")

    normalized = _coerce_mappings_structure(mappings)
    if not normalized:
        return ""

    lines: list[str] = ["<crm_mappings>"]
    for obj_name, field_map in normalized.items():
        lines.append(f"  {obj_name}:")
        if isinstance(field_map, dict):
            for field_name, locator in field_map.items():
                lines.append(f"    {field_name}: {locator}")
    lines.append("</crm_mappings>")
    return "\n".join(lines)


def get_crm_user_summary_context(context_data: dict[str, Any]) -> str:
    summary = None
    if isinstance(context_data, dict):
        summary = context_data.get("crm_user_summary") or context_data.get("salesforce_user_summary")
        if summary is None and isinstance(context_data.get("additional_context"), dict):
            summary = context_data["additional_context"].get("crm_user_summary") or context_data["additional_context"].get("salesforce_user_summary")

    if not isinstance(summary, dict) or not summary:
        return ""

    user = summary.get("user") or {}
    account_count = summary.get("account_count")
    total_arr = summary.get("total_arr")
    renewals_q = summary.get("renewals_current_quarter")
    health = summary.get("health_breakdown") or {}

    lines: list[str] = ["<crm_user_summary>"]
    if isinstance(user, dict) and user:
        lines.append("  user:")
        for k in ("id", "title", "department"):
            if user.get(k) is not None:
                lines.append(f"    {k}: {user.get(k)}")

    if account_count is not None:
        lines.append(f"  accounts_owned: {account_count}")
    if total_arr is not None:
        lines.append(f"  total_arr: {total_arr}")
    if renewals_q is not None:
        lines.append(f"  renewals_current_quarter: {renewals_q}")

    if isinstance(health, dict) and health:
        lines.append("  health_breakdown:")
        for label, count in health.items():
            lines.append(f"    {label}: {count}")

    lines.append("</crm_user_summary>")
    return "\n".join(lines)


def get_crm_fiscal_quarters_context(context_data: dict[str, Any]) -> str:
    quarters = None
    if isinstance(context_data, dict):
        quarters = context_data.get("crm_fiscal_quarters") or context_data.get("salesforce_fiscal_quarters")
        if quarters is None and isinstance(context_data.get("additional_context"), dict):
            quarters = context_data["additional_context"].get("crm_fiscal_quarters") or context_data["additional_context"].get("salesforce_fiscal_quarters")

    if not isinstance(quarters, list) or not quarters:
        return ""

    lines: list[str] = ["<crm_fiscal_quarters>"]

    from datetime import datetime

    current_year = datetime.now().year

    relevant_quarters = []
    for q in quarters:
        if isinstance(q, dict):
            year = q.get("year")
            if year and year >= current_year - 1 and year <= current_year + 1:
                relevant_quarters.append(q)

    relevant_quarters.sort(key=lambda x: (x.get("year", 0), x.get("quarter", 0)))
    for q in relevant_quarters[:3]:
        year = q.get("year")
        quarter = q.get("quarter")
        start = q.get("startDate", "").split()[0]
        end = q.get("endDate", "").split()[0]
        if year and quarter:
            lines.append(f"  {year} Q{quarter}: {start} to {end}")

    lines.append("  (pattern continues quarterly)")
    lines.append("</crm_fiscal_quarters>")
    return "\n".join(lines)


def get_crm_rep_hierarchy_context(context_data: dict[str, Any]) -> str:
    hierarchy = None
    if isinstance(context_data, dict):
        hierarchy = context_data.get("crm_rep_hierarchy") or context_data.get("salesforce_rep_hierarchy")
        if hierarchy is None and isinstance(context_data.get("additional_context"), dict):
            hierarchy = context_data["additional_context"].get("crm_rep_hierarchy") or context_data["additional_context"].get("salesforce_rep_hierarchy")

    if not isinstance(hierarchy, dict) or not hierarchy:
        return ""

    lines: list[str] = ["<crm_rep_hierarchy>"]

    reps = hierarchy.get("reps", {})
    tree = hierarchy.get("tree", {})

    current_user_id = None
    user_summary = context_data.get("crm_user_summary") or context_data.get("salesforce_user_summary") or context_data.get("additional_context", {}).get(
        "crm_user_summary", {}
    )
    if isinstance(user_summary, dict) and user_summary.get("user", {}).get("id"):
        current_user_id = user_summary["user"]["id"]

    is_manager = False
    team_size = 0
    if current_user_id and isinstance(tree, dict):
        subordinates = tree.get(current_user_id, [])
        if isinstance(subordinates, list) and subordinates:
            is_manager = True
            team_size = len(subordinates)

    role = "team_manager" if is_manager else "individual_rep"
    lines.append(f"  user_role: {role}")

    if is_manager:
        lines.append(f"  team_size: {team_size}")

    if isinstance(reps, dict):
        lines.append(f"  total_reps_in_org: {len(reps)}")

    lines.append("</crm_rep_hierarchy>")
    return "\n".join(lines)


def get_crm_agent_context(context_data: dict[str, Any]) -> str:
    parts = []
    parts.append(get_crm_user_summary_context(context_data))
    parts.append(get_crm_rep_hierarchy_context(context_data))
    parts.append(get_crm_fiscal_quarters_context(context_data))
    parts.append(get_crm_mappings_context(context_data))
    body = "\n\n".join([p for p in parts if p and p.strip()]).strip()
    if not body:
        return ""
    return f"<crm_context>\n{body}\n</crm_context>"
