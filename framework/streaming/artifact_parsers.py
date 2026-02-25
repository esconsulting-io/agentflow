"""
Artifact parsers for converting XML content to structured data.

Uses generic XML-to-dict parsing for all artifact types.
"""
import json
import xmltodict
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Registry of known artifact types (DB-backed, stateful components)
# The middleware uses these to detect which XML tags are artifacts
ARTIFACT_TYPES: set[str] = {
    "draft_email",
    "draft_meeting_invite",
    "draft_slack_message",
    "slack_channel_history",
    "slack_thread_history",
    "draft_plan",
    "draft_task",
    "draft_account_summary",
    "account_summary",
    "company_news",
}

# Artifact types that should be visible in-stream before the closing tag arrives.
# This is intentionally opt-in while we roll out streaming UI states.
STREAMING_ARTIFACT_TYPES: set[str] = {
    "draft_email",
    "draft_meeting_invite",
    "draft_slack_message",
    "slack_channel_history",
    "slack_thread_history",
    "draft_plan",
    "draft_task",
    "draft_account_summary",
    "account_summary",
    "company_news",
}

# UI component tags that need buffering but NOT database storage
# These are display-only components parsed by the frontend
UI_COMPONENT_TAGS: set[str] = {
    # Data display
    "timeline",
    "kpi",
    # Text formatting
    "highlight",
    "code",
    "json",
    # Interactive elements
    "quiz",
    "map",
    "badge",
    "task_list",
    "task",
    "cta",
    "word_cloud",
    # Citations (inline, but may span chunks)
    "cite",
}

# UI component tags that should stream through raw text immediately.
# The frontend parser handles incomplete tags progressively.
UNBUFFERED_UI_COMPONENT_TAGS: set[str] = {
    "table",
    "line_chart",
    "bar_chart",
    "donut_chart",
    "sparkline",
    "calendar",
    "meetings",
    "email_timeline",
    "activity_timeline",
}

# Tags that use self-closing syntax: <tag attr="..." />
SELF_CLOSING_TAGS: set[str] = {
    "badge",
    "cite",
}

# Combined set for pattern matching - all tags that need buffering
ALL_BUFFERED_TAGS: set[str] = ARTIFACT_TYPES | UI_COMPONENT_TAGS


def parse_artifact_xml(artifact_type: str, xml_content: str) -> dict[str, Any]:
    """Parse artifact XML into structured dict using generic XML parsing.
    
    Args:
        artifact_type: The type of artifact (e.g., "draft_email")
        xml_content: The full XML content including tags
    
    Returns:
        Structured artifact content as a dict
    """
    try:
        # Parse XML to dict
        parsed = xmltodict.parse(xml_content)
        
        # Extract the artifact content (removes the outer tag)
        data = parsed.get(artifact_type, {})
        
        # Remove any XML attributes (prefixed with @)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not k.startswith("@")}

        if isinstance(data, list):
            return {"items": data}

        if isinstance(data, str):
            stripped = data.strip()
            if not stripped:
                return {}

            try:
                parsed_json = json.loads(stripped)
            except json.JSONDecodeError:
                return {"value": stripped}

            if isinstance(parsed_json, dict):
                return parsed_json
            if isinstance(parsed_json, list):
                return {"items": parsed_json}
            return {"value": parsed_json}

        if data is None:
            return {}

        return {"value": data}
        
    except Exception as e:
        logger.error(f"Failed to parse {artifact_type} artifact: {e}")
        # Return raw content on parse error
        return {"raw_xml": xml_content, "parse_error": str(e)}


def register_artifact_type(artifact_type: str) -> None:
    """Register a new artifact type.
    
    Args:
        artifact_type: The artifact type identifier (matches XML tag name)
    """
    ARTIFACT_TYPES.add(artifact_type)
    logger.info(f"Registered artifact type: {artifact_type}")
