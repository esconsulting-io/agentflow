"""
Stream middleware for processing LLM streams with XML tag buffering.

This middleware buffers streaming output, detects XML tags (both artifacts and UI components),
and ensures complete tags are emitted atomically to prevent partial rendering on the frontend.

Two categories of tags are handled:
1. Artifacts (draft_email, draft_meeting_invite): Creates DB records, emits [artifact:type:id] markers
2. UI Components (meetings, charts, etc.): Buffers until complete, emits raw XML
"""
import re
from typing import Any

from framework.attachments import search_attachment_files
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ArtifactService
from framework.streaming.artifact_parsers import (
    ALL_BUFFERED_TAGS,
    ARTIFACT_TYPES,
    SELF_CLOSING_TAGS,
    parse_artifact_xml,
)

logger = get_logger()

# Pattern to detect opening tags for all buffered tag types
# Matches: <meetings>, <draft_email id="...">, <table data='...'>, etc.
TAG_OPEN_PATTERN = re.compile(r"<(" + "|".join(ALL_BUFFERED_TAGS) + r")(?:\s+[^>]*)?>")

# Pattern to detect self-closing tags: <table ... />, <sparkline ... />
SELF_CLOSING_PATTERN = re.compile(
    r"<(" + "|".join(SELF_CLOSING_TAGS) + r")(?:\s+[^>]*)?\s*/>"
)

# Pattern to detect potential partial opening tags at end of buffer
# This prevents emitting incomplete tags like "<cale" when more data is coming
PARTIAL_TAG_PATTERN = re.compile(r"<[a-z_]*$")

# Buffer size safeguards to prevent memory issues with malformed XML
MAX_BUFFER_SIZE = 512 * 1024  # 512KB - generous limit for large tables/data
BUFFER_WARNING_SIZE = 256 * 1024  # 256KB - log warning when exceeded


class ArtifactMiddleware:
    """
    Processes LLM stream, buffers XML tags until complete, and emits them atomically.
    
    Handles two categories:
    1. Artifacts (draft_email, draft_meeting_invite): Creates DB records, emits [artifact:type:id]
    2. UI Components (calendar, meetings, charts, etc.): Emits complete XML for frontend parsing
    
    This prevents the frontend from seeing partial XML tags during streaming.
    
    Usage:
        middleware = ArtifactMiddleware(conversation_id, message_id)
        for chunk in llm_stream:
            processed = await middleware.process_chunk(chunk)
            yield processed
        # Handle any remaining buffered content
        final = await middleware.flush()
        if final:
            yield final
    """

    def __init__(self, conversation_id: str, message_id: str):
        """Initialize the middleware.
        
        Args:
            conversation_id: The conversation ID for artifact creation
            message_id: The assistant message ID that is creating artifacts
        """
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.buffer = ""
        self.in_tag = False  # True when buffering inside a tag
        self.tag_type: str | None = None  # The current tag type being buffered
        self.tag_start: str | None = None  # The opening tag string

    async def process_chunk(self, chunk: str) -> str:
        """Process a streaming chunk from the LLM.
        
        Returns:
            Processed chunk to emit to frontend. May return empty string
            while buffering tag content.
        """
        self.buffer += chunk
        
        if self.in_tag:
            return await self._process_tag_buffer()
        else:
            return await self._process_normal_buffer()

    async def _process_normal_buffer(self) -> str:
        """Process buffer when not inside a tag.
        
        Handles:
        1. Self-closing tags (emit complete tag immediately)
        2. Opening tags (start buffering until closing tag)
        3. Partial tags at buffer end (keep buffering)
        """
        # First, check for complete self-closing tags and emit them
        # Process all self-closing tags in sequence
        while True:
            self_close_match = SELF_CLOSING_PATTERN.search(self.buffer)
            if not self_close_match:
                break
            
            # Emit everything before the self-closing tag, then the tag itself
            before = self.buffer[:self_close_match.start()]
            tag = self_close_match.group(0)
            after = self.buffer[self_close_match.end():]
            
            # Update buffer to remaining content and continue processing
            self.buffer = after
            
            # Emit: content before + complete tag + recursively process remaining
            remaining = await self._process_normal_buffer()
            return before + tag + remaining
        
        # Check if we have an opening tag for content-bearing tags
        match = TAG_OPEN_PATTERN.search(self.buffer)
        
        if match:
            tag_type = match.group(1)
            
            # Skip if this is a self-closing tag type but not self-closed
            # (we already handled self-closing above, so this is <table ...> not <table .../>)
            # These need to wait for </table> closing tag
            
            # Found an opening tag - start buffering
            self.tag_type = tag_type
            self.tag_start = match.group(0)
            self.in_tag = True
            
            # Emit everything before the tag
            output = self.buffer[:match.start()]
            self.buffer = self.buffer[match.start():]
            
            # Continue processing to check if closing tag is already in buffer
            # This handles the case where entire tag is in one chunk
            tag_output = await self._process_tag_buffer()
            return output + tag_output
        
        # Check for partial tag at end (could be start of a buffered tag)
        partial_match = PARTIAL_TAG_PATTERN.search(self.buffer)
        if partial_match:
            # Keep the partial tag in buffer, emit the rest
            output = self.buffer[:partial_match.start()]
            self.buffer = self.buffer[partial_match.start():]
            return output
        
        # No tag-related content, emit everything
        output = self.buffer
        self.buffer = ""
        return output

    async def _process_tag_buffer(self) -> str:
        """Process buffer when inside a tag, waiting for closing tag.
        
        Includes safeguards for malformed XML that never closes.
        """
        buffer_size = len(self.buffer)
        
        # Safeguard: Warn if buffer is getting large
        if buffer_size > BUFFER_WARNING_SIZE:
            logger.warning(
                f"Tag buffer for <{self.tag_type}> is large: {buffer_size} bytes. "
                f"Possible unclosed tag or very large content."
            )
        
        # Safeguard: Flush if buffer exceeds max size (malformed XML protection)
        if buffer_size > MAX_BUFFER_SIZE:
            logger.error(
                f"Tag buffer for <{self.tag_type}> exceeded max size ({MAX_BUFFER_SIZE} bytes). "
                f"Flushing incomplete tag as raw content."
            )
            output = self.buffer
            self.buffer = ""
            self.in_tag = False
            self.tag_type = None
            self.tag_start = None
            return output
        
        # Look for closing tag
        closing_tag = f"</{self.tag_type}>"
        closing_idx = self.buffer.find(closing_tag)
        
        if closing_idx != -1:
            # Found closing tag - extract complete tag content
            tag_end = closing_idx + len(closing_tag)
            tag_xml = self.buffer[:tag_end]
            remaining = self.buffer[tag_end:]
            
            # Determine how to handle based on tag type
            if self.tag_type in ARTIFACT_TYPES:
                # Artifact: Create DB record and emit marker
                try:
                    artifact_ref = await self._create_or_update_artifact(tag_xml)
                    output = artifact_ref
                except Exception as e:
                    logger.error(f"Failed to create artifact: {e}")
                    # On error, emit the raw XML
                    output = tag_xml
            else:
                # UI Component: Emit complete XML directly (no DB storage)
                # Frontend will parse and render the component
                output = tag_xml
            
            # Reset state
            self.buffer = remaining
            self.in_tag = False
            self.tag_type = None
            self.tag_start = None
            
            # Return output + any remaining content processed
            return output + await self._process_normal_buffer()
        
        # Still waiting for closing tag - keep buffering
        return ""

    def _enrich_email_attachments(self, content: dict[str, Any]) -> dict[str, Any]:
        """Enrich draft_email attachments with file metadata from conversation.
        
        Converts attachment strings to objects with name, size, and type.
        """
        attachments = content.get("attachments")
        if not attachments:
            return content
        
        # Handle comma-separated string format
        if isinstance(attachments, str):
            attachments = [a.strip() for a in attachments.split(",") if a.strip()]
        
        if not isinstance(attachments, list):
            return content
        
        # Look up conversation attachments to get file metadata
        conv_attachments = search_attachment_files(
            conversation_id=self.conversation_id,
            limit=100,
        )
        # Create lookup by filename for size and type
        metadata_lookup = {
            att["original_name"]: {
                "file_id": att.get("file_id"),
                "size": att.get("file_size", 0),
                "type": att.get("file_type", ""),
            }
            for att in conv_attachments
        }
        
        # Enrich attachments with metadata
        enriched = []
        for att in attachments:
            if isinstance(att, str):
                # Convert string to object with metadata lookup
                meta = metadata_lookup.get(att, {})
                enriched.append({
                    "file_id": meta.get("file_id"),
                    "name": att,
                    "size": meta.get("size", 0),
                    "type": meta.get("type", ""),
                })
            elif isinstance(att, dict):
                # Already an object, ensure it has size and type
                if "name" in att:
                    meta = metadata_lookup.get(att["name"], {})
                    if "file_id" not in att:
                        att["file_id"] = meta.get("file_id")
                    if "size" not in att:
                        att["size"] = meta.get("size", 0)
                    if "type" not in att:
                        att["type"] = meta.get("type", "")
                enriched.append(att)
            else:
                enriched.append(att)
        
        content["attachments"] = enriched
        return content

    async def _create_or_update_artifact(self, artifact_xml: str) -> str:
        """Parse artifact XML and create or update database record.
        
        If the XML includes an `id` attribute (e.g., `<draft_email id="art_abc123">`),
        the agent is signaling it wants to update an existing artifact. Otherwise,
        a new artifact is created with a backend-assigned ID.
        
        Returns:
            The artifact reference string [artifact:type:id]
        """
        # Check if artifact has an id attribute (agent is updating an existing artifact)
        id_match = re.search(r'id=["\']([^"\']+)["\']', artifact_xml)
        existing_id = id_match.group(1) if id_match else None
        
        # Parse the artifact content
        content = parse_artifact_xml(self.tag_type, artifact_xml)
        
        # Enrich draft_email attachments with file sizes
        if self.tag_type == "draft_email":
            content = self._enrich_email_attachments(content)
        
        if existing_id:
            # Agent is updating an existing artifact
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=existing_id,
                content=content,
                updated_by_part_id=self.message_id,
            )
            if artifact:
                return f"[artifact:{self.tag_type}:{artifact.artifact_id}]"
            else:
                logger.warning(f"Artifact {existing_id} not found for update, creating new")
        
        # Create new artifact
        artifact = await ArtifactService.create_artifact(
            conversation_id=self.conversation_id,
            artifact_type=self.tag_type,
            content=content,
            created_by_part_id=self.message_id,
        )
        
        return f"[artifact:{self.tag_type}:{artifact.artifact_id}]"

    async def flush(self) -> str:
        """Flush any remaining buffer content.
        
        Call this at the end of the stream to emit any remaining content.
        
        Returns:
            Any remaining buffer content
        """
        if self.in_tag:
            # Stream ended with incomplete tag - emit raw
            logger.warning(f"Stream ended with incomplete {self.tag_type} tag")
            output = self.buffer
            self.buffer = ""
            self.in_tag = False
            self.tag_type = None
            self.tag_start = None
            return output
        
        output = self.buffer
        self.buffer = ""
        return output


async def wrap_stream_with_artifact_middleware(
    stream: Any,
    conversation_id: str,
    message_id: str,
) -> Any:
    """Wrap an async generator stream with artifact middleware.
    
    This is a convenience function to wrap any async generator that yields
    string chunks with artifact processing.
    
    Args:
        stream: Async generator yielding string chunks
        conversation_id: The conversation ID
        message_id: The assistant message ID
    
    Yields:
        Processed chunks with artifact references
    """
    middleware = ArtifactMiddleware(conversation_id, message_id)
    
    async for chunk in stream:
        processed = await middleware.process_chunk(chunk)
        if processed:
            yield processed
    
    # Flush remaining content
    final = await middleware.flush()
    if final:
        yield final
