"""
Salesforce Context Service.

Fetches and formats SFDC record context for inclusion in agent prompts.
"""

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from typing import Any

from framework.logging.enhanced_logger import get_logger
from tools.salesforce.client_singleton import get_salesforce_client
from tools.salesforce.salesforce_client import run_in_threadpool

logger = get_logger()

SFDC_USER_CONTEXT_TTL_SECONDS = 60 * 60
USER_CONTEXT_TTL_SECONDS = 60 * 60
SFDC_DEFAULTS_TTL_SECONDS = 24 * 60 * 60
_EMPTY_RESULT_TTL_SECONDS = 60

_runtime_context_cache: dict[str, tuple[float, str]] = {}
_runtime_context_inflight: dict[str, asyncio.Task[str]] = {}
_MAX_CACHE_SIZE = 5000
_last_cache_eviction: float = 0.0


def _cache_identity() -> str:
    """Best-effort per-user cache identity derived from bearer token."""
    try:
        from framework.context.tool_context import (
            get_bearer_token,
            get_tenant_id,
            get_user_id,
        )

        bearer = get_bearer_token()
        if isinstance(bearer, str) and bearer.strip():
            return hashlib.sha256(bearer.strip().encode("utf-8")).hexdigest()

        tenant_id = get_tenant_id()
        user_id = get_user_id()
        if isinstance(tenant_id, str) and tenant_id.strip() and isinstance(user_id, str) and user_id.strip():
            context_key = f"{tenant_id.strip()}:{user_id.strip()}"
            return hashlib.sha256(context_key.encode("utf-8")).hexdigest()
    except Exception:
        pass
    return "anonymous"


async def _get_cached_runtime_block(*, cache_key: str, ttl_seconds: int, fetcher: Callable[[], Awaitable[str]]) -> str:
    now = time.monotonic()
    cached = _runtime_context_cache.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    task = _runtime_context_inflight.get(cache_key)
    if task is None:
        task = asyncio.create_task(fetcher())
        _runtime_context_inflight[cache_key] = task

    try:
        value = await task
    except Exception as e:
        logger.warning("Runtime context fetch failed for key '%s': %s", cache_key, e)
        value = ""
    finally:
        if _runtime_context_inflight.get(cache_key) is task:
            _runtime_context_inflight.pop(cache_key, None)

    normalized = value if isinstance(value, str) else ""
    effective_ttl = ttl_seconds if normalized else _EMPTY_RESULT_TTL_SECONDS
    _runtime_context_cache[cache_key] = (time.monotonic() + effective_ttl, normalized)

    # Periodic eviction: remove expired entries every 60s or when cache is large
    global _last_cache_eviction
    now = time.monotonic()
    if len(_runtime_context_cache) > _MAX_CACHE_SIZE or now - _last_cache_eviction > 60:
        expired = [k for k, (exp, _) in _runtime_context_cache.items() if exp <= now]
        for k in expired:
            del _runtime_context_cache[k]
        if len(_runtime_context_cache) > _MAX_CACHE_SIZE:
            oldest = sorted(_runtime_context_cache, key=lambda k: _runtime_context_cache[k][0])
            for k in oldest[: len(_runtime_context_cache) - _MAX_CACHE_SIZE]:
                del _runtime_context_cache[k]
        _last_cache_eviction = now

    return normalized


# Field definitions for each object type
ACCOUNT_FIELDS = [
    "Id",
    "Name",
    "Website",
    "Industry",
    "Type",
    "AnnualRevenue",
    "BillingCity",
    "BillingState",
    "BillingCountry",
    "Phone",
    "Owner.Name",
    "Description",
]

OPPORTUNITY_FIELDS = [
    "Id",
    "Name",
    "StageName",
    "Amount",
    "CloseDate",
    "Probability",
    "Account.Name",
    "Account.Id",
    "Owner.Name",
    "Type",
    "Description",
]

CONTACT_FIELDS = [
    "Id",
    "Name",
    "FirstName",
    "LastName",
    "Email",
    "Phone",
    "Title",
    "Account.Name",
    "Account.Id",
    "Owner.Name",
    "MailingCity",
    "MailingState",
]


def _safe_str(value: Any) -> str:
    try:
        return "" if value is None else str(value)
    except Exception:
        return ""


async def _resolve_sfdc_user_id(email: str) -> str | None:
    """Resolve Salesforce User.Id from email via SOQL (same pattern as Integration.ts)."""
    try:
        sf_client = await _get_ready_salesforce_client()
        if sf_client is None:
            return None
        escaped_email = email.replace("\\", "\\\\").replace("'", "\\'")
        result = await run_in_threadpool(
            sf_client.sf.query,
            f"SELECT Id FROM User WHERE Username = '{escaped_email}' OR Email = '{escaped_email}' LIMIT 1",
        )
        records = result.get("records", []) if isinstance(result, dict) else []
        if records:
            return records[0].get("Id")
        return None
    except Exception as e:
        logger.warning("Failed to resolve SFDC user ID for email %s: %s", email, e)
        return None


async def _fetch_user_context_data() -> dict[str, Any] | None:
    """Fetch shared user context data from Syncly GraphQL API.

    Returns a dict with keys: me, sfdc_user_id, account_count, rep_overview,
    is_manager, direct_report_ids, reps, fiscal_quarters.
    Returns None if GraphQL is unavailable.
    """
    from framework.context.tool_context import get_bearer_token
    from tools.graphql.client_singleton import get_graphql_client

    bearer = get_bearer_token()

    gql = await get_graphql_client()
    if gql is None:
        return None

    me_query = "query Me {\n  me {\n    userId\n    email\n    title\n    department\n  }\n}"
    owned_accounts_query = (
        "query GetOwnedAccounts($userId: String!) {\n"
        "  getOwnedAccounts(query: { userId: $userId }) {\n"
        "    id\n"
        "    name\n"
        "  }\n"
        "}"
    )
    rep_hierarchy_query = "query GetRepHierarchy {\n  getRepHierarchy {\n    reps\n    tree\n  }\n}"
    fiscal_quarters_query = (
        "query GetAllFiscalQuarters {\n"
        "  getAllFiscalQuarters {\n"
        "    uuid\n"
        "    year\n"
        "    quarter\n"
        "    startDate\n"
        "    endDate\n"
        "  }\n"
        "}"
    )

    me_data = await gql.execute("Me", me_query, bearer_token_override=bearer)
    me = (me_data or {}).get("me") if isinstance(me_data, dict) else None
    if not isinstance(me, dict) or not _safe_str(me.get("userId")).strip():
        return None
    user_id = _safe_str(me.get("userId")).strip()
    user_email = _safe_str(me.get("email")).strip()

    sfdc_user_id = await _resolve_sfdc_user_id(user_email) if user_email else None
    if not sfdc_user_id:
        logger.warning(
            "Could not resolve SFDC User.Id; SFDC context will be incomplete.",
            event="sfdc_user_resolution_failed",
            data={"email": user_email, "auth0_id": user_id},
        )

    owned = await gql.execute(
        "GetOwnedAccounts",
        owned_accounts_query,
        variables={"userId": user_id},
        bearer_token_override=bearer,
    )
    owned_accounts = (owned or {}).get("getOwnedAccounts") if isinstance(owned, dict) else None
    account_count = len(owned_accounts) if isinstance(owned_accounts, list) else None

    hierarchy_data = await gql.execute("GetRepHierarchy", rep_hierarchy_query, bearer_token_override=bearer)
    rep_h = (hierarchy_data or {}).get("getRepHierarchy") if isinstance(hierarchy_data, dict) else None
    reps = rep_h.get("reps") if isinstance(rep_h, dict) else None
    tree = rep_h.get("tree") if isinstance(rep_h, dict) else None

    direct_report_ids: list[str] = []
    if isinstance(tree, dict):
        maybe = tree.get(user_id)
        if isinstance(maybe, list):
            direct_report_ids = [_safe_str(x) for x in maybe if _safe_str(x).strip()]

    is_manager = bool(direct_report_ids)

    from tools.salesforce.rep_to_account_mapping import fetch_rep_overview

    fiscal_task = gql.execute(
        "GetAllFiscalQuarters",
        fiscal_quarters_query,
        bearer_token_override=bearer,
    )
    fiscal, rep_overview = await asyncio.gather(fiscal_task, fetch_rep_overview())

    q_list = (fiscal or {}).get("getAllFiscalQuarters") if isinstance(fiscal, dict) else None

    return {
        "me": me,
        "sfdc_user_id": sfdc_user_id,
        "account_count": account_count,
        "rep_overview": rep_overview,
        "is_manager": is_manager,
        "direct_report_ids": direct_report_ids,
        "reps": reps,
        "fiscal_quarters": q_list,
    }


def _render_shared_context_lines(data: dict[str, Any]) -> list[str]:
    """Render the shared context lines (book-of-business, hierarchy, fiscal quarters).

    Used by both the SFDC context block and the generic user context block.
    """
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

    rep_overview = data.get("rep_overview")
    account_count = data.get("account_count")
    if isinstance(rep_overview, dict):
        lines.append(f"  total_accounts: {rep_overview.get('total_accounts', 0)}")
        by_type = rep_overview.get("accounts_by_type")
        if isinstance(by_type, dict) and by_type:
            lines.append("  accounts_by_type:")
            for acct_type, count in by_type.items():
                lines.append(f"    {acct_type}: {count}")
        lines.append(f"  open_opportunities: {rep_overview.get('open_opportunities', 0)}")
        by_stage = rep_overview.get("open_opportunities_by_stage")
        if isinstance(by_stage, dict) and by_stage:
            lines.append("  opportunities_by_stage:")
            for stage, info in by_stage.items():
                cnt = info.get("count", 0) if isinstance(info, dict) else 0
                amt = info.get("total_amount") if isinstance(info, dict) else None
                suffix = f" (${amt:,.0f})" if amt is not None else ""
                lines.append(f"    {stage}: {cnt}{suffix}")
    elif account_count is not None:
        lines.append(f"  accounts_managed: {_safe_str(account_count)}")

    # Hierarchy (IC vs manager + direct reports)
    is_manager = data.get("is_manager", False)
    direct_report_ids = data.get("direct_report_ids", [])
    reps = data.get("reps")
    lines.append("  rep_hierarchy:")
    lines.append(f"    role: {'manager' if is_manager else 'ic'}")
    if direct_report_ids:
        lines.append(f"    direct_reports: {len(direct_report_ids)}")
        sample_ids = direct_report_ids[:10]
        if isinstance(reps, dict) and sample_ids:
            lines.append("    direct_report_sample:")
            for rid in sample_ids:
                rep = reps.get(rid)
                rep = rep if isinstance(rep, dict) else None
                rep_email = _safe_str(rep.get("email")).strip() if rep else ""
                rep_title = _safe_str(rep.get("title")).strip() if rep else ""
                if rep_email or rep_title:
                    extra = " ".join([x for x in [rep_email, rep_title] if x]).strip()
                    lines.append(f"      - {rid}: {extra}")
                else:
                    lines.append(f"      - {rid}")

    # Fiscal quarter dates (company calendar via Syncly API)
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


async def _build_sfdc_user_context_block() -> str:
    """Build SFDC-specific user context block (includes sfdc_user_id)."""
    try:
        data = await _fetch_user_context_data()
        if data is None:
            return ""

        lines: list[str] = ["<salesforce_context>"]
        if data.get("sfdc_user_id"):
            lines.append(f"  sfdc_user_id: {data['sfdc_user_id']}")
        lines.extend(_render_shared_context_lines(data))
        lines.append("</salesforce_context>")

        if len(lines) <= 2:
            return ""
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build SFDC user context block: %s", e)
        return ""


async def _build_user_context_block() -> str:
    """Build generic user context block (no SFDC-specific data).

    Contains book-of-business overview, rep hierarchy, and fiscal quarters.
    Used by agents that don't need SFDC-specific identifiers.
    """
    try:
        data = await _fetch_user_context_data()
        if data is None:
            return ""

        lines: list[str] = ["<user_context>"]
        lines.extend(_render_shared_context_lines(data))
        lines.append("</user_context>")

        if len(lines) <= 2:
            return ""
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build user context block: %s", e)
        return ""


async def build_sfdc_user_context_block() -> str:
    cache_key = f"sfdc_user_context:{_cache_identity()}"
    return await _get_cached_runtime_block(
        cache_key=cache_key,
        ttl_seconds=SFDC_USER_CONTEXT_TTL_SECONDS,
        fetcher=_build_sfdc_user_context_block,
    )


async def build_user_context_block() -> str:
    """Cached generic user context block for non-SFDC agents."""
    cache_key = f"user_context:{_cache_identity()}"
    return await _get_cached_runtime_block(
        cache_key=cache_key,
        ttl_seconds=USER_CONTEXT_TTL_SECONDS,
        fetcher=_build_user_context_block,
    )


async def _build_salesforce_defaults_block_uncached() -> str:
    """
    Build a compact block describing tenant-specific SFDC field locators.

    Source of truth: Syncly GraphQL `mappings` table (no fallbacks).
    Best-effort: returns "" if GraphQL/mappings not available.
    """
    try:
        from tools.salesforce.context_tools import get_salesforce_field_mappings

        result = await get_salesforce_field_mappings()
        all_mappings = result.get("mappings") if isinstance(result, dict) else None
        if not isinstance(all_mappings, dict) or not all_mappings:
            return ""

        lines: list[str] = ["<salesforce_field_mappings>"]
        for obj_name, field_map in all_mappings.items():
            if not isinstance(field_map, dict) or not field_map:
                continue
            lines.append(f"  {obj_name}:")
            for field_name, locator in field_map.items():
                if isinstance(locator, str) and locator.strip():
                    lines.append(f"    {field_name}: {locator.strip()}")
        lines.append("</salesforce_field_mappings>")
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build Salesforce defaults block: %s", e)
        return ""


async def build_salesforce_defaults_block() -> str:
    cache_key = f"sfdc_defaults:{_cache_identity()}"
    return await _get_cached_runtime_block(
        cache_key=cache_key,
        ttl_seconds=SFDC_DEFAULTS_TTL_SECONDS,
        fetcher=_build_salesforce_defaults_block_uncached,
    )


async def _get_ready_salesforce_client():
    sf_client = await get_salesforce_client()
    if not sf_client or not sf_client.sf:
        logger.warning("Salesforce client not available for context fetching")
        return None
    if not await sf_client.ensure_valid_token():
        logger.warning("Failed to ensure valid Salesforce token for context")
        return None
    return sf_client


async def _fetch_context_by_type(sf_client, record_type: str, record_id: str) -> str | None:
    if record_type == "account":
        return await _fetch_account_context(sf_client, record_id)
    if record_type == "opportunity":
        return await _fetch_opportunity_context(sf_client, record_id)
    if record_type == "contact":
        return await _fetch_contact_context(sf_client, record_id)
    logger.warning(f"Unknown SFDC context type: {record_type}")
    return None


async def _collect_sfdc_context_entries(
    sf_client,
    context_ids: list[dict[str, str]],
) -> list[dict[str, str]]:
    async def _fetch_single(item: dict[str, str]) -> dict[str, str] | None:
        record_type = item.get("type", "").lower()
        record_id = item.get("id", "")
        if not record_type or not record_id:
            return None
        try:
            content = await _fetch_context_by_type(sf_client, record_type, record_id)
        except Exception as e:
            logger.error(f"Error fetching SFDC context for {record_type} {record_id}: {e}")
            return None
        if not content:
            return None
        return {
            "type": record_type,
            "id": record_id,
            "name": item.get("name", "") or "",
            "content": content,
        }

    return [
        entry
        for entry in await asyncio.gather(*(_fetch_single(item) for item in context_ids))
        if isinstance(entry, dict)
    ]


async def get_sfdc_context(context_ids: list[dict[str, str]]) -> str:
    """
    Fetch and format SFDC context for the given record IDs.

    Args:
        context_ids: List of dicts with 'type' and 'id' keys
                    e.g., [{"type": "account", "id": "001xxx"}, {"type": "contact", "id": "003xxx"}]

    Returns:
        Formatted context string ready for prompt inclusion
    """
    if not context_ids:
        return ""

    sf_client = await _get_ready_salesforce_client()
    if sf_client is None:
        return ""

    entries = await _collect_sfdc_context_entries(sf_client, context_ids)
    context_parts = [entry["content"] for entry in entries if entry.get("content")]

    if not context_parts:
        return ""

    return "<sfdc_context>\n" + "\n".join(context_parts) + "\n</sfdc_context>"


async def get_sfdc_entity_contexts(
    context_ids: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """
    Fetch SFDC context as per-entity payloads suitable for context aggregation.

    Returns a list of dicts:
      { system: "salesforce", type: "...", id: "...", name: "...", content: "..." }
    """
    if not context_ids:
        return []

    sf_client = await _get_ready_salesforce_client()
    if sf_client is None:
        return []

    entries = await _collect_sfdc_context_entries(sf_client, context_ids)
    return [
        {
            "system": "salesforce",
            "type": entry["type"],
            "id": entry["id"],
            "name": entry["name"],
            "content": entry["content"],
        }
        for entry in entries
    ]


async def _fetch_account_context(sf_client, account_id: str) -> str | None:
    """Fetch and format account context."""
    fields = ", ".join(ACCOUNT_FIELDS)
    soql = f"SELECT {fields} FROM Account WHERE Id = '{account_id}' LIMIT 1"

    result = await run_in_threadpool(sf_client.sf.query, soql)
    records = result.get("records", [])

    if not records:
        return None

    rec = records[0]
    name = rec.get("Name", "Unknown")

    lines = [f'<account_context id="{account_id}" name="{name}">']

    if rec.get("Industry"):
        lines.append(f"- Industry: {rec['Industry']}")
    if rec.get("Website"):
        lines.append(f"- Website: {rec['Website']}")
    if rec.get("Type"):
        lines.append(f"- Type: {rec['Type']}")
    if rec.get("AnnualRevenue"):
        lines.append(f"- Annual Revenue: ${rec['AnnualRevenue']:,.0f}")
    if rec.get("Phone"):
        lines.append(f"- Phone: {rec['Phone']}")

    # Location
    location_parts = []
    if rec.get("BillingCity"):
        location_parts.append(rec["BillingCity"])
    if rec.get("BillingState"):
        location_parts.append(rec["BillingState"])
    if rec.get("BillingCountry"):
        location_parts.append(rec["BillingCountry"])
    if location_parts:
        lines.append(f"- Location: {', '.join(location_parts)}")

    # Owner
    if rec.get("Owner") and rec["Owner"].get("Name"):
        lines.append(f"- Owner: {rec['Owner']['Name']}")

    if rec.get("Description"):
        desc = rec["Description"][:200] + "..." if len(rec.get("Description", "")) > 200 else rec["Description"]
        lines.append(f"- Description: {desc}")

    lines.append(f"To query more about this account: SELECT ... FROM Account WHERE Id = '{account_id}'")
    lines.append("</account_context>")

    return "\n".join(lines)


async def _fetch_opportunity_context(sf_client, opp_id: str) -> str | None:
    """Fetch and format opportunity context."""
    fields = ", ".join(OPPORTUNITY_FIELDS)
    soql = f"SELECT {fields} FROM Opportunity WHERE Id = '{opp_id}' LIMIT 1"

    result = await run_in_threadpool(sf_client.sf.query, soql)
    records = result.get("records", [])

    if not records:
        return None

    rec = records[0]
    name = rec.get("Name", "Unknown")

    lines = [f'<opportunity_context id="{opp_id}" name="{name}">']

    if rec.get("Account") and rec["Account"].get("Name"):
        lines.append(f"- Account: {rec['Account']['Name']}")
    if rec.get("StageName"):
        lines.append(f"- Stage: {rec['StageName']}")
    if rec.get("Amount"):
        lines.append(f"- Amount: ${rec['Amount']:,.0f}")
    if rec.get("CloseDate"):
        lines.append(f"- Close Date: {rec['CloseDate']}")
    if rec.get("Probability"):
        lines.append(f"- Probability: {rec['Probability']}%")
    if rec.get("Type"):
        lines.append(f"- Type: {rec['Type']}")
    if rec.get("Owner") and rec["Owner"].get("Name"):
        lines.append(f"- Owner: {rec['Owner']['Name']}")

    if rec.get("Description"):
        desc = rec["Description"][:200] + "..." if len(rec.get("Description", "")) > 200 else rec["Description"]
        lines.append(f"- Description: {desc}")

    lines.append(f"To query more about this opportunity: SELECT ... FROM Opportunity WHERE Id = '{opp_id}'")
    lines.append("</opportunity_context>")

    return "\n".join(lines)


async def _fetch_contact_context(sf_client, contact_id: str) -> str | None:
    """Fetch and format contact context."""
    fields = ", ".join(CONTACT_FIELDS)
    soql = f"SELECT {fields} FROM Contact WHERE Id = '{contact_id}' LIMIT 1"

    result = await run_in_threadpool(sf_client.sf.query, soql)
    records = result.get("records", [])

    if not records:
        return None

    rec = records[0]
    name = rec.get("Name", "Unknown")

    lines = [f'<contact_context id="{contact_id}" name="{name}">']

    if rec.get("Account") and rec["Account"].get("Name"):
        lines.append(f"- Account: {rec['Account']['Name']}")
    if rec.get("Email"):
        lines.append(f"- Email: {rec['Email']}")
    if rec.get("Title"):
        lines.append(f"- Title: {rec['Title']}")
    if rec.get("Phone"):
        lines.append(f"- Phone: {rec['Phone']}")

    # Location
    location_parts = []
    if rec.get("MailingCity"):
        location_parts.append(rec["MailingCity"])
    if rec.get("MailingState"):
        location_parts.append(rec["MailingState"])
    if location_parts:
        lines.append(f"- Location: {', '.join(location_parts)}")

    if rec.get("Owner") and rec["Owner"].get("Name"):
        lines.append(f"- Owner: {rec['Owner']['Name']}")

    lines.append(f"To query more about this contact: SELECT ... FROM Contact WHERE Id = '{contact_id}'")
    lines.append("</contact_context>")

    return "\n".join(lines)
