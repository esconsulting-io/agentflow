"""
Salesforce Search Endpoints.

This module provides endpoints for searching Salesforce records
for use in the @ mention context feature.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.context.tool_context import set_full_context
from framework.utils.salesforce_links import build_salesforce_record_url
from tools.salesforce.client_singleton import get_salesforce_client
from tools.salesforce.core import run_in_threadpool

logger = get_logger()

router = APIRouter(
    prefix="/sfdc",
    tags=["salesforce"],
    dependencies=[Depends(get_current_user)]
)
security = HTTPBearer()


class SfdcRecord(BaseModel):
    """A Salesforce record for the mention dropdown."""
    id: str
    name: str
    type: str  # account, opportunity, contact, or custom object types
    subtitle: str | None = None  # Secondary info like email or account name
    record_url: str | None = None  # Canonical Salesforce record URL
    url: str | None = None  # Backward-compatible alias for record_url
    metadata: dict[str, Any] | None = None


class SfdcSearchResponse(BaseModel):
    """Response from SFDC search endpoint."""
    accounts: list[SfdcRecord]
    opportunities: list[SfdcRecord]
    contacts: list[SfdcRecord]


@router.get("/search", response_model=SfdcSearchResponse)
async def search_sfdc_records(
    q: str = Query(..., min_length=1, description="Search query"),
    types: str | None = Query(None, description="Comma-separated types: account,opportunity,contact"),
    limit: int = Query(10, ge=1, le=50, description="Max results per type"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
) -> SfdcSearchResponse:
    """
    Search Salesforce records owned by the current user.
    
    Returns matching Accounts, Opportunities, and Contacts for use
    in the @ mention context feature.
    """
    # Set context for SFDC tools
    set_full_context(
        bearer_token=credentials.credentials,
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id
    )
    
    sf_client = await get_salesforce_client()
    if not sf_client or not sf_client.sf:
        raise HTTPException(
            status_code=503,
            detail="Salesforce connection not available"
        )
    
    # Ensure valid token
    if not await sf_client.ensure_valid_token():
        raise HTTPException(
            status_code=503,
            detail="Failed to authenticate with Salesforce"
        )
    
    # Get instance URL for building record URLs
    instance_url = sf_client.instance_url or ""
    
    # Parse types filter
    type_filter = set()
    if types:
        type_filter = {t.strip().lower() for t in types.split(",")}
    else:
        type_filter = {"account", "opportunity", "contact"}
    
    # Escape query for SOQL
    safe_query = q.replace("'", "\\'").replace("\\", "\\\\")
    
    accounts: list[SfdcRecord] = []
    opportunities: list[SfdcRecord] = []
    contacts: list[SfdcRecord] = []
    
    try:
        # Search Accounts
        if "account" in type_filter:
            account_soql = f"""
                SELECT Id, Name, Website, Industry, Type
                FROM Account
                WHERE Name LIKE '%{safe_query}%'
                ORDER BY Name ASC
                LIMIT {limit}
            """
            result = await run_in_threadpool(sf_client.sf.query, account_soql)
            for rec in result.get("records", []):
                subtitle_parts = []
                if rec.get("Industry"):
                    subtitle_parts.append(rec["Industry"])
                if rec.get("Website"):
                    subtitle_parts.append(rec["Website"])
                
                # Build record URL
                rec_url = None
                if instance_url and rec.get("Id"):
                    try:
                        rec_url = build_salesforce_record_url(instance_url, rec["Id"])
                    except Exception:
                        rec_url = None
                
                accounts.append(SfdcRecord(
                    id=rec["Id"],
                    name=rec["Name"],
                    type="account",
                    subtitle=" • ".join(subtitle_parts) if subtitle_parts else None,
                    record_url=rec_url,
                    url=rec_url,  # Backward-compat alias
                    metadata={
                        "website": rec.get("Website"),
                        "industry": rec.get("Industry"),
                        "account_type": rec.get("Type"),
                    }
                ))
        
        # Search Opportunities
        if "opportunity" in type_filter:
            opp_soql = f"""
                SELECT Id, Name, StageName, Amount, CloseDate, Account.Name
                FROM Opportunity
                WHERE Name LIKE '%{safe_query}%'
                ORDER BY Name ASC
                LIMIT {limit}
            """
            result = await run_in_threadpool(sf_client.sf.query, opp_soql)
            for rec in result.get("records", []):
                subtitle_parts = []
                if rec.get("Account") and rec["Account"].get("Name"):
                    subtitle_parts.append(rec["Account"]["Name"])
                if rec.get("StageName"):
                    subtitle_parts.append(rec["StageName"])
                if rec.get("Amount"):
                    subtitle_parts.append(f"${rec['Amount']:,.0f}")
                
                # Build record URL
                rec_url = None
                if instance_url and rec.get("Id"):
                    try:
                        rec_url = build_salesforce_record_url(instance_url, rec["Id"])
                    except Exception:
                        rec_url = None
                
                opportunities.append(SfdcRecord(
                    id=rec["Id"],
                    name=rec["Name"],
                    type="opportunity",
                    subtitle=" • ".join(subtitle_parts) if subtitle_parts else None,
                    record_url=rec_url,
                    url=rec_url,  # Backward-compat alias
                    metadata={
                        "account_name": rec.get("Account", {}).get("Name") if rec.get("Account") else None,
                        "stage_name": rec.get("StageName"),
                        "amount": rec.get("Amount"),
                        "close_date": rec.get("CloseDate"),
                    }
                ))
        
        # Search Contacts
        if "contact" in type_filter:
            contact_soql = f"""
                SELECT Id, Name, Email, Title, Account.Name
                FROM Contact
                WHERE Name LIKE '%{safe_query}%'
                ORDER BY Name ASC
                LIMIT {limit}
            """
            result = await run_in_threadpool(sf_client.sf.query, contact_soql)
            for rec in result.get("records", []):
                subtitle_parts = []
                if rec.get("Title"):
                    subtitle_parts.append(rec["Title"])
                if rec.get("Account") and rec["Account"].get("Name"):
                    subtitle_parts.append(rec["Account"]["Name"])
                
                # Build record URL
                rec_url = None
                if instance_url and rec.get("Id"):
                    try:
                        rec_url = build_salesforce_record_url(instance_url, rec["Id"])
                    except Exception:
                        rec_url = None
                
                contacts.append(SfdcRecord(
                    id=rec["Id"],
                    name=rec["Name"],
                    type="contact",
                    subtitle=" • ".join(subtitle_parts) if subtitle_parts else None,
                    record_url=rec_url,
                    url=rec_url,  # Backward-compat alias
                    metadata={
                        "email": rec.get("Email"),
                        "title": rec.get("Title"),
                        "account_name": rec.get("Account", {}).get("Name") if rec.get("Account") else None,
                    }
                ))
    
    except Exception as e:
        logger.error(f"Error searching Salesforce: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to search Salesforce: {str(e)}"
        )
    
    return SfdcSearchResponse(
        accounts=accounts,
        opportunities=opportunities,
        contacts=contacts
    )

