"""
CRM entity resolver — resolves @ mention refs via GraphQL.

Uses synclyAccount / synclyContact / synclyOpportunity for record detail.
All data sourced from the core API; agentflow is CRM-agnostic.
"""

from __future__ import annotations

import asyncio
from typing import Any

from framework.context.entity_resolvers import entity_resolver
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.prompts.utils import xml_attr
from framework.utils.graphql_helper import execute_graphql
from tools.records.queries import (
    GET_ACCOUNT_QUERY as _SYNCLY_ACCOUNT_QUERY,
    GET_CONTACT_QUERY as _SYNCLY_CONTACT_QUERY,
    GET_OPPORTUNITY_QUERY as _SYNCLY_OPPORTUNITY_QUERY,
)

logger = get_logger()


def _canonical_record_id(data: dict[str, Any], *field_names: str, fallback: str = "") -> str:
    for field_name in field_names:
        value = data.get(field_name)
        if isinstance(value, str) and value and value == value.strip():
            return value
    return fallback


def _format_account_context(data: dict[str, Any]) -> str:
    """Format account data into a prompt-friendly string."""
    name = data.get("name") or data.get("accountName") or "Unknown"
    record_id = _canonical_record_id(data, "accountId")
    source = data.get("sourceRecord") or {}

    lines = [f'<account_context id="{xml_attr(record_id)}" name="{xml_attr(name)}">']

    if source.get("Industry"):
        lines.append(f"- Industry: {source['Industry']}")
    if source.get("Website") or data.get("website"):
        lines.append(f"- Website: {source.get('Website') or data.get('website')}")
    if source.get("Type"):
        lines.append(f"- Type: {source['Type']}")
    if source.get("AnnualRevenue"):
        try:
            lines.append(f"- Annual Revenue: ${float(source['AnnualRevenue']):,.0f}")
        except (ValueError, TypeError):
            lines.append(f"- Annual Revenue: {source['AnnualRevenue']}")
    if source.get("Phone"):
        lines.append(f"- Phone: {source['Phone']}")

    location_parts = []
    for key in ("BillingCity", "BillingState", "BillingCountry"):
        if source.get(key):
            location_parts.append(str(source[key]))
    if location_parts:
        lines.append(f"- Location: {', '.join(location_parts)}")

    if source.get("Description"):
        desc = str(source["Description"])
        if len(desc) > 200:
            desc = desc[:200] + "..."
        lines.append(f"- Description: {desc}")

    custom = data.get("customFields")
    if isinstance(custom, dict) and custom:
        non_null = {k: v for k, v in custom.items() if v is not None}
        if non_null:
            sample = dict(list(non_null.items())[:5])
            lines.append(f"- Custom fields: {sample}")

    lines.append("</account_context>")
    return "\n".join(lines)


def _format_contact_context(data: dict[str, Any]) -> str:
    name = f"{data.get('firstName', '')} {data.get('lastName', '')}".strip() or "Unknown"
    record_id = _canonical_record_id(data, "id", "contactId")
    source = data.get("sourceRecord") or {}

    lines = [f'<contact_context id="{xml_attr(record_id)}" name="{xml_attr(name)}">']

    if data.get("email") or source.get("Email"):
        lines.append(f"- Email: {data.get('email') or source.get('Email')}")
    if source.get("Title"):
        lines.append(f"- Title: {source['Title']}")
    if source.get("Phone"):
        lines.append(f"- Phone: {source['Phone']}")

    account_name = source.get("Account", {}).get("Name") if isinstance(source.get("Account"), dict) else None
    if account_name:
        lines.append(f"- Account: {account_name}")

    location_parts = []
    for key in ("MailingCity", "MailingState"):
        if source.get(key):
            location_parts.append(str(source[key]))
    if location_parts:
        lines.append(f"- Location: {', '.join(location_parts)}")

    lines.append("</contact_context>")
    return "\n".join(lines)


def _format_opportunity_context(data: dict[str, Any]) -> str:
    name = data.get("name", "Unknown")
    record_id = _canonical_record_id(data, "id", "opportunityId")
    source = data.get("sourceRecord") or {}

    lines = [f'<opportunity_context id="{xml_attr(record_id)}" name="{xml_attr(name)}">']

    account_name = source.get("Account", {}).get("Name") if isinstance(source.get("Account"), dict) else None
    if account_name:
        lines.append(f"- Account: {account_name}")
    if source.get("StageName"):
        lines.append(f"- Stage: {source['StageName']}")
    if source.get("Amount"):
        try:
            lines.append(f"- Amount: ${float(source['Amount']):,.0f}")
        except (ValueError, TypeError):
            lines.append(f"- Amount: {source['Amount']}")
    if source.get("CloseDate"):
        lines.append(f"- Close Date: {source['CloseDate']}")
    if source.get("Probability"):
        lines.append(f"- Probability: {source['Probability']}%")
    if source.get("Type"):
        lines.append(f"- Type: {source['Type']}")

    if source.get("Description"):
        desc = str(source["Description"])
        if len(desc) > 200:
            desc = desc[:200] + "..."
        lines.append(f"- Description: {desc}")

    lines.append("</opportunity_context>")
    return "\n".join(lines)


_QUERY_MAP = {
    "account": (
        "GetSynclyAccount",
        _SYNCLY_ACCOUNT_QUERY,
        "accountId",
        "synclyAccount",
        _format_account_context,
        ("accountId",),
    ),
    "opportunity": (
        "GetSynclyOpportunity",
        _SYNCLY_OPPORTUNITY_QUERY,
        "opportunityId",
        "synclyOpportunity",
        _format_opportunity_context,
        ("id", "opportunityId"),
    ),
    "contact": (
        "GetSynclyContact",
        _SYNCLY_CONTACT_QUERY,
        "contactId",
        "synclyContact",
        _format_contact_context,
        ("id", "contactId"),
    ),
}

CRM_CONTEXT_RESOLVER_MAX_CONCURRENCY = 10


async def _resolve_single(ref: dict[str, Any]) -> dict[str, Any] | None:
    record_type = str(ref.get("ref_type") or "").lower()
    record_id = str(ref.get("ref_id") or "")
    if not record_type or not record_id:
        return None

    entry = _QUERY_MAP.get(record_type)
    if not entry:
        logger.warning(f"Unknown CRM entity type for context resolution: {record_type}")
        return None

    op_name, query, var_name, result_key, formatter, id_fields = entry

    try:
        data = await execute_graphql(op_name, query, variables={var_name: record_id}, tool_name="crm_entity_resolver")
        record = (data or {}).get(result_key)
        if not isinstance(record, dict):
            return None

        content = formatter(record)
        resolved_id = _canonical_record_id(record, *id_fields, fallback=record_id)
        record_name = str(ref.get("label") or "")
        if not record_name:
            if record_type == "account":
                record_name = record.get("accountName", "")
            elif record_type == "contact":
                record_name = f"{record.get('firstName', '')} {record.get('lastName', '')}".strip()
            else:
                record_name = record.get("name", "")
        return {
            "system": "crm",
            "type": record_type,
            "id": resolved_id,
            "name": record_name,
            "content": content,
        }
    except (ValueError, TypeError, RuntimeError, ToolError) as e:
        logger.warning(f"Failed to resolve CRM entity {record_type} {record_id}: {e}")
        return None


@entity_resolver("crm")
async def resolve_crm_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve CRM entity @ mentions via GraphQL (synclyAccount, etc.)."""
    sem = asyncio.Semaphore(CRM_CONTEXT_RESOLVER_MAX_CONCURRENCY)

    async def _resolve_bounded(ref: dict[str, Any]) -> dict[str, Any] | None:
        async with sem:
            return await _resolve_single(ref)

    results = await asyncio.gather(*(_resolve_bounded(ref) for ref in refs), return_exceptions=True)
    return [r for r in results if isinstance(r, dict)]


@entity_resolver("syncly")
async def resolve_syncly_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve Syncly CRM refs while leaving workflow-only refs as stored metadata."""
    crm_refs = [ref for ref in refs if str(ref.get("ref_type") or "").lower() in _QUERY_MAP]
    if not crm_refs:
        return []
    return await resolve_crm_entities(crm_refs)
