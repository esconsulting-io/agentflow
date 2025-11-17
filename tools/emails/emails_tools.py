"""
Email Tools for EmailsAgent

Clean, unified GraphQL-based tools mirroring the meetings tools pattern.
These tools interact with the email endpoints defined in your API's GraphQL schema.
"""

from typing import Any
import logging
from datetime import datetime, timedelta

from framework.decorators import tool
from framework.base_client import depends_on_client
from framework.llm.tool_context import get_bearer_token
from config.error_handling import ToolError
from tools.graphql.client_singleton import get_graphql_client

# Use dynamic agent name for consistency
EMAILS_AGENT_NAME = "EmailsAgent"

logger = logging.getLogger(__name__)

# GraphQL Queries
FETCH_EMAILS_QUERY = """
query FetchEmails($input: FetchEmailsInput) {
  fetchEmails(input: $input) {
    id
    threadId
    from {
      id
      email
      closestRecordUuid
    }
    to {
      id
      email
      closestRecordUuid
    }
    cc {
      id
      email
      closestRecordUuid
    }
    subject
    messageId
    hashedEmailId
    direction
    sourceRecordId
    messageTimestamp
    snippet
    body
    createdByUserId
    updatedByUserId
  }
}
"""

FETCH_RECORD_THREADS_QUERY = """
query FetchRecordThreads($input: FetchRecordEmailsInput!) {
  fetchRecordThreads(input: $input) {
    id
    numberOfEmails
    lastEmailTimestamp
    emails {
      id
      threadId
      from {
        id
        email
        closestRecordUuid
      }
      to {
        id
        email
        closestRecordUuid
      }
      cc {
        id
        email
        closestRecordUuid
      }
      subject
      messageId
      hashedEmailId
      direction
      sourceRecordId
      messageTimestamp
      snippet
      body
      createdByUserId
      updatedByUserId
    }
  }
}
"""

# GraphQL Mutations
SEND_EMAIL_MUTATION = """
mutation SendEmail($input: SendEmailInput!) {
  sendEmail(input: $input)
}
"""

CREATE_EMAIL_DRAFT_MUTATION = """
mutation CreateEmailDraft($input: CreateEmailDraftInput!) {
  createEmailDraft(input: $input) {
    success
    draft_id
    message
  }
}
"""

def _filter_emails_by_time(emails: list, days_back: int | None = None, start_date: str | None = None, end_date: str | None = None) -> list:
    """Helper function to filter emails by time range."""
    if not days_back and not start_date and not end_date:
        return emails
    
    filtered = []
    
    # Calculate time bounds
    cutoff_date = None
    if days_back:
        cutoff_date = datetime.now() - timedelta(days=days_back)
    
    start_dt = None
    if start_date:
        try:
            start_dt = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
        except (ValueError, AttributeError):
            pass
    
    end_dt = None 
    if end_date:
        try:
            end_dt = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
        except (ValueError, AttributeError):
            pass
    
    for email in emails:
        message_timestamp = email.get("messageTimestamp")
        if not message_timestamp:
            continue
            
        try:
            # Handle different timestamp formats
            if message_timestamp.endswith('Z'):
                email_date = datetime.fromisoformat(message_timestamp.replace('Z', '+00:00'))
            elif '+' in message_timestamp or '-' in message_timestamp[-6:]:
                email_date = datetime.fromisoformat(message_timestamp)
            else:
                # Assume UTC if no timezone info
                email_date = datetime.fromisoformat(message_timestamp + '+00:00')
            
            # Apply time filters
            if cutoff_date and email_date < cutoff_date:
                continue
            if start_dt and email_date < start_dt:
                continue  
            if end_dt and email_date > end_dt:
                continue
                
            filtered.append(email)
        except (ValueError, AttributeError, TypeError):
            # If we can't parse the date, include it to be safe
            filtered.append(email)
    
    return filtered

def _filter_emails_by_participants(emails: list, sender_email: str | None = None, sender_domain: str | None = None, 
                                   recipient_email: str | None = None, recipient_domain: str | None = None) -> list:
    """Helper function to filter emails by sender/recipient."""
    if not any([sender_email, sender_domain, recipient_email, recipient_domain]):
        return emails
        
    filtered = []
    
    for email in emails:
        include_email = True
        
        # Check sender filters
        if sender_email or sender_domain:
            sender_match = False
            if email.get("from"):
                for sender in email["from"]:
                    sender_addr = sender.get("email", "").lower()
                    if sender_email and sender_addr == sender_email.lower():
                        sender_match = True
                        break
                    if sender_domain and sender_addr.endswith(f"@{sender_domain.lower()}"):
                        sender_match = True
                        break
            if not sender_match:
                include_email = False
        
        # Check recipient filters  
        if include_email and (recipient_email or recipient_domain):
            recipient_match = False
            # Check both to and cc fields
            for field in ["to", "cc"]:
                if email.get(field):
                    for recipient in email[field]:
                        recipient_addr = recipient.get("email", "").lower()
                        if recipient_email and recipient_addr == recipient_email.lower():
                            recipient_match = True
                            break
                        if recipient_domain and recipient_addr.endswith(f"@{recipient_domain.lower()}"):
                            recipient_match = True 
                            break
                    if recipient_match:
                        break
            if not recipient_match:
                include_email = False
        
        if include_email:
            filtered.append(email)
    
    return filtered

@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="emails",
    description="Query emails with flexible filtering options including dates, senders, recipients, subjects, and records. Main email search tool mirroring the meetings() pattern.",
    tags=["emails", "search", "filter", "graphql"],
    group="Emails", 
    icon="gmail",
    icon_type="custom",
)
async def emails(
    record_id: str | None = None,
    days_back: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    sender_email: str | None = None,
    sender_domain: str | None = None,
    recipient_email: str | None = None,
    recipient_domain: str | None = None,
    subject_keywords: str | None = None,
    thread_id: str | None = None,
    direction: str | None = None,  # "INBOUND" or "OUTBOUND"
    limit: int | None = None,
) -> dict[str, Any]:
    """
    Query emails with flexible filtering options.
    
    Args:
        record_id: Filter emails associated with a specific record
        days_back: Number of days back to search (alternative to start_date/end_date)
        start_date: Start date for email search (ISO format)
        end_date: End date for email search (ISO format)  
        sender_email: Filter by specific sender email address
        sender_domain: Filter by sender domain (e.g., "company.com")
        recipient_email: Filter by specific recipient email address
        recipient_domain: Filter by recipient domain
        subject_keywords: Filter by keywords in subject line (case-insensitive)
        thread_id: Filter by specific thread ID
        direction: Filter by email direction ("INBOUND" or "OUTBOUND")
        limit: Maximum number of results to return
    
    Returns:
        dict: Filtered email results matching the criteria
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="emails")
    
    # If querying for a specific record, use the threads endpoint
    if record_id:
        variables = {
            "input": {
                "recordId": record_id,
                "days": days_back or 30
            }
        }
        
        logger.info(f"Fetching email threads for record {record_id}")
        bearer_token = get_bearer_token()
        data = await client.execute(
            "FetchRecordThreads",
            FETCH_RECORD_THREADS_QUERY,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
        )
        
        # Extract emails from threads for consistent response format
        if "fetchRecordThreads" in data:
            all_emails = []
            for thread in data["fetchRecordThreads"]:
                all_emails.extend(thread.get("emails", []))
            emails_list = all_emails
        elif "data" in data and "fetchRecordThreads" in data["data"]:
            all_emails = []
            for thread in data["data"]["fetchRecordThreads"]:
                all_emails.extend(thread.get("emails", []))
            emails_list = all_emails
        else:
            emails_list = []
            
    else:
        # Fetch emails from database (user-wide or record-specific)
        bearer_token = get_bearer_token()
        
        # Build input for fetchEmails query
        fetch_input = {
            "days": days_back or 7,
            "limit": limit or 50
        }
        
        # Optional filters
        if direction:
            fetch_input["direction"] = direction
        
        data = await client.execute(
            "FetchEmails",
            FETCH_EMAILS_QUERY,
            variables={"input": fetch_input},
            profile="default",
            bearer_token_override=bearer_token
        )
    
    # Handle both wrapped and unwrapped GraphQL responses
    if "fetchEmails" in data:
        emails_list = data["fetchEmails"]
    elif "data" in data and "fetchEmails" in data["data"]:
        emails_list = data["data"]["fetchEmails"]  
    else:
        return {"data": {"fetchEmails": []}}
    
    if not emails_list:
        emails_list = []
    
    # Apply client-side filters
    if days_back or start_date or end_date:
        emails_list = _filter_emails_by_time(emails_list, days_back, start_date, end_date)
    
    if sender_email or sender_domain or recipient_email or recipient_domain:
        emails_list = _filter_emails_by_participants(emails_list, sender_email, sender_domain, recipient_email, recipient_domain)
    
    if subject_keywords:
        keywords_lower = subject_keywords.lower()
        emails_list = [email for email in emails_list 
                      if email.get("subject", "") and keywords_lower in email["subject"].lower()]
    
    if thread_id:
        emails_list = [email for email in emails_list if email.get("threadId") == thread_id]
    
    if direction:
        emails_list = [email for email in emails_list if email.get("direction") == direction.upper()]
    
    # Apply limit
    if limit and limit > 0:
        emails_list = emails_list[:limit]
    
    # Sort by timestamp (most recent first)
    emails_list.sort(key=lambda x: x.get("messageTimestamp", ""), reverse=True)
    
    
    return {
        "data": {
            "fetchEmails": emails_list
        }
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_threads",
    description="Get email threads for a specific record, similar to how meetings are tracked per account. Useful for CRM integration.",
    tags=["emails", "threads", "records", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def email_threads(
    record_id: str,
    days: int = 30
) -> dict[str, Any]:
    """
    Get email threads associated with a specific record.
    
    Args:
        record_id: The ID of the record to fetch email threads for
        days: Number of days to look back for emails (default: 30)
    
    Returns:
        dict: Email threads with metadata and all emails in each thread
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="email_threads")
    
    variables = {
        "input": {
            "recordId": record_id,
            "days": days
        }
    }
    
    bearer_token = get_bearer_token()
    data = await client.execute(
        "FetchRecordThreads",
        FETCH_RECORD_THREADS_QUERY,
        variables=variables,
        profile="default",
        bearer_token_override=bearer_token
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="draft_email",
    description="Create an actual Gmail draft in your inbox that you can review and send later. Creates a real draft in Gmail, not just local formatting.",
    tags=["emails", "draft", "compose", "gmail"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def draft_email(
    to: str,
    subject: str,
    body: str,
    cc: str | None = None,
    bcc: str | None = None,
) -> dict[str, Any]:
    """
    Create an actual Gmail draft that appears in your Gmail drafts folder.
    
    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)  
        body: Email body content (required)
        cc: CC recipients (optional, comma-separated)
        bcc: BCC recipients (optional, comma-separated)
    
    Returns:
        dict: Gmail draft creation result with draft ID for future sending
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="draft_email")
    
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="draft_email")
        
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="draft_email")
    
    # Basic email validation
    def validate_email_format(email: str) -> bool:
        return "@" in email and "." in email
    
    if not validate_email_format(to.strip()):
        raise ToolError(f"Invalid email format: {to}", tool_name="draft_email")
    
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="draft_email")
    
    variables = {
        "input": {
            "to": to.strip(),
            "subject": subject.strip(),
            "body": body.strip()
        }
    }
    
    # Add optional CC/BCC if provided
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    
    logger.info(f"Creating Gmail draft for {to} with subject: {subject}")
    
    try:
        bearer_token = get_bearer_token()
        data = await client.execute(
            "CreateEmailDraft",
            CREATE_EMAIL_DRAFT_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
        )
        
        # Handle both wrapped and unwrapped GraphQL responses
        draft_result = None
        if "createEmailDraft" in data:
            draft_result = data["createEmailDraft"]
        elif "data" in data and "createEmailDraft" in data["data"]:
            draft_result = data["data"]["createEmailDraft"]
        
        if draft_result and draft_result.get("success"):
            return {
                "success": True,
                "message": draft_result.get("message", "Gmail draft created successfully"),
                "draft_id": draft_result.get("draft_id"),
                "gmail_draft_created": True,
                "draft": {
                    "to": to.strip(),
                    "subject": subject.strip(),
                    "body": body.strip(),
                    "cc": cc.strip() if cc else None,
                    "bcc": bcc.strip() if bcc else None,
                    "status": "gmail_draft",
                    "draft_id": draft_result.get("draft_id"),
                    "created_at": datetime.now().isoformat()
                }
            }
        else:
            error_msg = draft_result.get("message", "Unknown error") if draft_result else "No response from server"
            return {
                "success": False,
                "message": f"Failed to create Gmail draft: {error_msg}",
                "draft_id": None,
                "gmail_draft_created": False
            }
            
    except Exception as e:
        logger.error(f"Error creating Gmail draft: {str(e)}")
        raise ToolError(f"Failed to create Gmail draft: {str(e)}", tool_name="draft_email")


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="send_email",
    description="Send an email to recipients with subject and body content. Uses Gmail integration to deliver the email.",
    tags=["emails", "send", "gmail", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def send_email(
    to: str,
    subject: str,
    body: str,
) -> dict[str, Any]:
    """
    Send an email using the Gmail integration.
    
    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)
        body: Email body content (required)
    
    Returns:
        dict: Send result with success status and message
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="send_email")
    
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="send_email")
        
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="send_email")
    
    # Basic email validation
    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="send_email")
    
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="send_email")
    
    variables = {
        "input": {
            "to": to,
            "subject": subject.strip(),
            "body": body.strip()
        }
    }
    
    logger.info(f"Sending email to {to} with subject: {subject}")
    
    try:
        bearer_token = get_bearer_token()
        data = await client.execute(
            "SendEmail",
            SEND_EMAIL_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
        )
        
        # Check the result
        success = False
        if "sendEmail" in data:
            success = data["sendEmail"]
        elif "data" in data and "sendEmail" in data["data"]:
            success = data["data"]["sendEmail"]
        
        if success:
            return {
                "success": True,
                "message": f"Email sent successfully to {to}",
                "details": {
                    "recipient": to,
                    "subject": subject.strip(),
                    "sent_at": datetime.now().isoformat()
                }
            }
        else:
            return {
                "success": False,
                "message": "Failed to send email - unknown error",
                "details": {
                    "recipient": to,
                    "subject": subject.strip()
                }
            }
            
    except Exception as e:
        logger.error(f"Error sending email: {str(e)}")
        raise ToolError(f"Failed to send email: {str(e)}", tool_name="send_email")
