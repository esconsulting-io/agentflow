"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create a Gmail draft and get open URL
- POST /emails/send - Send an email via Gmail
"""

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from typing import Any
import logging

from tools.graphql.client_singleton import get_graphql_client

logger = logging.getLogger(__name__)

# Router with authentication required for all routes
router = APIRouter(
    prefix="/emails",
    tags=["emails"],
    dependencies=[Depends(get_current_user)]
)

# GraphQL Mutations
CREATE_EMAIL_DRAFT_MUTATION = """
mutation CreateEmailDraft($input: CreateEmailDraftInput!) {
  createEmailDraft(input: $input) {
    success
    draft_id
    message
  }
}
"""

SEND_EMAIL_MUTATION = """
mutation SendEmail($input: SendEmailInput!) {
  sendEmail(input: $input)
}
"""


class CreateDraftRequest(BaseModel):
    """Request to create an email draft"""
    to: str = Field(..., description="Recipient email address")
    subject: str = Field(..., description="Email subject line")
    body: str = Field(..., description="Email body content (can be HTML)")
    cc: str | None = Field(None, description="CC recipients (comma-separated)")
    bcc: str | None = Field(None, description="BCC recipients (comma-separated)")


class CreateDraftResponse(BaseModel):
    """Response after creating an email draft"""
    success: bool = Field(..., description="Whether draft was created successfully")
    draft_id: str | None = Field(None, description="Gmail draft ID")
    gmail_url: str | None = Field(None, description="URL to open draft in Gmail")
    message: str = Field(..., description="Status message")


class SendEmailRequest(BaseModel):
    """Request to send an email"""
    to: str = Field(..., description="Recipient email address")
    subject: str = Field(..., description="Email subject line")
    body: str = Field(..., description="Email body content (can be HTML)")
    cc: str | None = Field(None, description="CC recipients (comma-separated)")
    bcc: str | None = Field(None, description="BCC recipients (comma-separated)")


class SendEmailResponse(BaseModel):
    """Response after sending an email"""
    success: bool = Field(..., description="Whether email was sent successfully")
    message: str = Field(..., description="Status message")


@router.post("/draft", response_model=CreateDraftResponse)
async def create_email_draft(request: CreateDraftRequest):
    """
    Create a Gmail draft and return a URL to open it in Gmail.
    
    This endpoint:
    1. Creates a draft in the user's Gmail account
    2. Returns the draft ID
    3. Provides a Gmail URL to open the draft
    
    The frontend can then show an "Open in Gmail" button with the returned URL.
    """
    try:
        # Validate inputs
        if not request.to or not request.to.strip():
            raise HTTPException(status_code=400, detail="Recipient email is required")
        
        if not request.subject or not request.subject.strip():
            raise HTTPException(status_code=400, detail="Email subject is required")
        
        if not request.body or not request.body.strip():
            raise HTTPException(status_code=400, detail="Email body is required")
        
        # Get GraphQL client
        client = await get_graphql_client()
        if client is None:
            raise HTTPException(status_code=503, detail="Email service not available")
        
        # Build variables - only include cc/bcc if they have actual values
        variables = {
            "input": {
                "to": request.to.strip(),
                "subject": request.subject.strip(),
                "body": request.body.strip()
            }
        }
        
        # Add optional fields ONLY if they have non-empty values
        # GraphQL requires omitting fields, not sending empty strings
        if request.cc and request.cc.strip():
            variables["input"]["cc"] = request.cc.strip()
        if request.bcc and request.bcc.strip():
            variables["input"]["bcc"] = request.bcc.strip()
        
        logger.info(f"Creating Gmail draft for {request.to} with subject: {request.subject}")
        
        # Execute GraphQL mutation
        data = await client.execute(
            "CreateEmailDraft",
            CREATE_EMAIL_DRAFT_MUTATION,
            variables=variables,
            profile="default"
        )
        
        # Parse response
        draft_result = None
        if "createEmailDraft" in data:
            draft_result = data["createEmailDraft"]
        elif "data" in data and "createEmailDraft" in data["data"]:
            draft_result = data["data"]["createEmailDraft"]
        
        if draft_result and draft_result.get("success"):
            draft_id = draft_result.get("draft_id")
            
            # Construct Gmail URL
            # Note: Gmail draft URLs use the format:
            # https://mail.google.com/mail/u/0/#drafts?compose=<draft_id>
            gmail_url = None
            if draft_id:
                gmail_url = f"https://mail.google.com/mail/u/0/#drafts?compose={draft_id}"
            
            return CreateDraftResponse(
                success=True,
                draft_id=draft_id,
                gmail_url=gmail_url,
                message=draft_result.get("message", "Draft created successfully")
            )
        else:
            error_msg = draft_result.get("message", "Unknown error") if draft_result else "No response from server"
            return CreateDraftResponse(
                success=False,
                draft_id=None,
                gmail_url=None,
                message=f"Failed to create draft: {error_msg}"
            )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating draft: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to create draft: {str(e)}")


@router.post("/send", response_model=SendEmailResponse)
async def send_email(request: SendEmailRequest):
    """
    Send an email immediately via Gmail.
    
    This bypasses the draft step and sends the email directly.
    """
    try:
        # Validate inputs
        if not request.to or not request.to.strip():
            raise HTTPException(status_code=400, detail="Recipient email is required")
        
        if not request.subject or not request.subject.strip():
            raise HTTPException(status_code=400, detail="Email subject is required")
        
        if not request.body or not request.body.strip():
            raise HTTPException(status_code=400, detail="Email body is required")
        
        # Get GraphQL client
        client = await get_graphql_client()
        if client is None:
            raise HTTPException(status_code=503, detail="Email service not available")
        
        # Build variables - only include cc/bcc if they have actual values
        variables = {
            "input": {
                "to": request.to.strip(),
                "subject": request.subject.strip(),
                "body": request.body.strip()
            }
        }
        
        # Add optional fields ONLY if they have non-empty values
        # GraphQL requires omitting fields, not sending empty strings
        if request.cc and request.cc.strip():
            variables["input"]["cc"] = request.cc.strip()
        if request.bcc and request.bcc.strip():
            variables["input"]["bcc"] = request.bcc.strip()
        
        logger.info(f"Sending email to {request.to} with subject: {request.subject}")
        
        # Execute GraphQL mutation
        data = await client.execute(
            "SendEmail",
            SEND_EMAIL_MUTATION,
            variables=variables,
            profile="default"
        )
        
        # Parse response
        success = False
        if "sendEmail" in data:
            success = data["sendEmail"]
        elif "data" in data and "sendEmail" in data["data"]:
            success = data["data"]["sendEmail"]
        
        if success:
            return SendEmailResponse(
                success=True,
                message=f"Email sent successfully to {request.to}"
            )
        else:
            return SendEmailResponse(
                success=False,
                message="Failed to send email"
            )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending email: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to send email: {str(e)}")

