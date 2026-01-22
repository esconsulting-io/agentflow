"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create an email draft (Gmail/Outlook); may return a Gmail open URL
- POST /emails/send - Send an email (Gmail/Outlook)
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
  sendEmail(input: $input) {
    success
    message_id
    message
  }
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
    message_id: str | None = Field(None, description="Provider message ID (if available)")
    message: str = Field(..., description="Status message")


@router.post("/draft", response_model=CreateDraftResponse)
async def create_email_draft(request: CreateDraftRequest):
    """
    Create an email draft via the user's connected email provider.
    
    This endpoint:
    1. Creates a draft in the user's connected email account (Gmail or Outlook)
    2. Returns the draft ID
    3. For Gmail, provides a URL to open the draft directly
    
    The frontend can then show an "Open Draft" button with the returned URL (Gmail only).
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
        
        logger.info(f"Creating email draft for {request.to} with subject: {request.subject}")
        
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
    Send an email immediately via the connected provider.
    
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
        send_result = None
        if "sendEmail" in data:
            send_result = data["sendEmail"]
        elif "data" in data and "sendEmail" in data["data"]:
            send_result = data["data"]["sendEmail"]

        if isinstance(send_result, dict) and send_result.get("success"):
            return SendEmailResponse(
                success=True,
                message_id=send_result.get("message_id"),
                message=send_result.get("message") or f"Email sent successfully to {request.to}"
            )
        else:
            message = None
            message_id = None
            if isinstance(send_result, dict):
                message = send_result.get("message")
                message_id = send_result.get("message_id")
            return SendEmailResponse(
                success=False,
                message_id=message_id,
                message=message or "Failed to send email"
            )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending email: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to send email: {str(e)}")

