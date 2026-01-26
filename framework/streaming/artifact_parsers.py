"""
Artifact parsers for converting XML content to structured data.

Uses generic XML-to-dict parsing for all artifact types.
"""
import xmltodict
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Registry of known artifact types
# The middleware uses these to detect which XML tags are artifacts
ARTIFACT_TYPES: set[str] = {
    "email_draft",
    "meeting_scheduler",
}


def parse_artifact_xml(artifact_type: str, xml_content: str) -> dict[str, Any]:
    """Parse artifact XML into structured dict using generic XML parsing.
    
    Args:
        artifact_type: The type of artifact (e.g., "email_draft")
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
            data = {k: v for k, v in data.items() if not k.startswith("@")}
        
        return data
        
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
