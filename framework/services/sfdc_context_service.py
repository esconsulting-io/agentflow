"""
Salesforce Context Service.

Fetches and formats SFDC record context for inclusion in agent prompts.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger
from tools.salesforce.client_singleton import get_salesforce_client
from tools.salesforce.core import run_in_threadpool

logger = get_logger()


# Field definitions for each object type
ACCOUNT_FIELDS = [
    "Id", "Name", "Website", "Industry", "Type", "AnnualRevenue",
    "BillingCity", "BillingState", "BillingCountry", "Phone",
    "Owner.Name", "Description"
]

OPPORTUNITY_FIELDS = [
    "Id", "Name", "StageName", "Amount", "CloseDate", "Probability",
    "Account.Name", "Account.Id", "Owner.Name", "Type", "Description"
]

CONTACT_FIELDS = [
    "Id", "Name", "FirstName", "LastName", "Email", "Phone", "Title",
    "Account.Name", "Account.Id", "Owner.Name", "MailingCity", "MailingState"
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
    
    sf_client = await get_salesforce_client()
    if not sf_client or not sf_client.sf:
        logger.warning("Salesforce client not available for context fetching")
        return ""
    
    if not await sf_client.ensure_valid_token():
        logger.warning("Failed to ensure valid Salesforce token for context")
        return ""
    
    context_parts = []
    
    for item in context_ids:
        record_type = item.get("type", "").lower()
        record_id = item.get("id", "")
        
        if not record_type or not record_id:
            continue
        
        try:
            if record_type == "account":
                context = await _fetch_account_context(sf_client, record_id)
            elif record_type == "opportunity":
                context = await _fetch_opportunity_context(sf_client, record_id)
            elif record_type == "contact":
                context = await _fetch_contact_context(sf_client, record_id)
            else:
                logger.warning(f"Unknown SFDC context type: {record_type}")
                continue
            
            if context:
                context_parts.append(context)
        except Exception as e:
            logger.error(f"Error fetching SFDC context for {record_type} {record_id}: {e}")
            continue
    
    if not context_parts:
        return ""
    
    return f"""<sfdc_context>
{chr(10).join(context_parts)}
</sfdc_context>"""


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

    sf_client = await get_salesforce_client()
    if not sf_client or not sf_client.sf:
        logger.warning("Salesforce client not available for context fetching")
        return []

    if not await sf_client.ensure_valid_token():
        logger.warning("Failed to ensure valid Salesforce token for context")
        return []

    entities: list[dict[str, Any]] = []
    for item in context_ids:
        record_type = item.get("type", "").lower()
        record_id = item.get("id", "")
        record_name = item.get("name", "") or ""

        if not record_type or not record_id:
            continue

        try:
            if record_type == "account":
                content = await _fetch_account_context(sf_client, record_id)
            elif record_type == "opportunity":
                content = await _fetch_opportunity_context(sf_client, record_id)
            elif record_type == "contact":
                content = await _fetch_contact_context(sf_client, record_id)
            else:
                logger.warning(f"Unknown SFDC context type: {record_type}")
                continue

            if not content:
                continue

            entities.append(
                {
                    "system": "salesforce",
                    "type": record_type,
                    "id": record_id,
                    "name": record_name,
                    "content": content,
                }
            )
        except Exception as e:
            logger.error(f"Error fetching SFDC context for {record_type} {record_id}: {e}")
            continue

    return entities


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

