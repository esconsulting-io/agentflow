"""
Artifact middleware for processing LLM streams.

This middleware buffers streaming output, detects artifact XML tags,
creates artifacts in the database, and emits clean [artifact:type:id] references.
"""
import re
from typing import Any

from framework.attachments import search_attachment_files
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ArtifactService
from framework.streaming.artifact_parsers import ARTIFACT_TYPES, parse_artifact_xml

logger = get_logger()

# Pattern to detect artifact type opening tags (e.g., <email_draft>, <meeting_scheduler>)
ARTIFACT_OPEN_PATTERN = re.compile(r"<(" + "|".join(ARTIFACT_TYPES) + r")(?:\s+[^>]*)?>")
# Pattern to detect potential partial opening tags at end of buffer
PARTIAL_TAG_PATTERN = re.compile(r"<[a-z_]*$")


class ArtifactMiddleware:
    """
    Processes LLM stream, detects artifact XML, creates DB records,
    emits clean [artifact:type:id] references.
    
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
        self.in_artifact = False
        self.artifact_type: str | None = None
        self.artifact_start_tag: str | None = None

    async def process_chunk(self, chunk: str) -> str:
        """Process a streaming chunk from the LLM.
        
        Returns:
            Processed chunk to emit to frontend. May return empty string
            while buffering artifact content.
        """
        self.buffer += chunk
        
        if self.in_artifact:
            return await self._process_artifact_buffer()
        else:
            return await self._process_normal_buffer()

    async def _process_normal_buffer(self) -> str:
        """Process buffer when not inside an artifact."""
        # Check if we have an artifact opening tag
        match = ARTIFACT_OPEN_PATTERN.search(self.buffer)
        
        if match:
            # Found an artifact opening tag
            self.artifact_type = match.group(1)
            self.artifact_start_tag = match.group(0)
            self.in_artifact = True
            
            # Emit everything before the artifact tag
            output = self.buffer[:match.start()]
            self.buffer = self.buffer[match.start():]
            return output
        
        # Check for partial tag at end (could be start of artifact tag)
        partial_match = PARTIAL_TAG_PATTERN.search(self.buffer)
        if partial_match:
            # Keep the partial tag in buffer, emit the rest
            output = self.buffer[:partial_match.start()]
            self.buffer = self.buffer[partial_match.start():]
            return output
        
        # No artifact-related content, emit everything
        output = self.buffer
        self.buffer = ""
        return output

    async def _process_artifact_buffer(self) -> str:
        """Process buffer when inside an artifact."""
        # Look for closing tag
        closing_tag = f"</{self.artifact_type}>"
        closing_idx = self.buffer.find(closing_tag)
        
        if closing_idx != -1:
            # Found closing tag - extract complete artifact
            artifact_end = closing_idx + len(closing_tag)
            artifact_xml = self.buffer[:artifact_end]
            remaining = self.buffer[artifact_end:]
            
            # Parse and create/update artifact
            try:
                artifact_ref = await self._create_or_update_artifact(artifact_xml)
                
                # Reset state
                self.buffer = remaining
                self.in_artifact = False
                self.artifact_type = None
                self.artifact_start_tag = None
                
                # Return artifact reference + any remaining content processed
                return artifact_ref + await self._process_normal_buffer()
            except Exception as e:
                logger.error(f"Failed to create artifact: {e}")
                # On error, emit the raw XML and continue
                self.buffer = remaining
                self.in_artifact = False
                self.artifact_type = None
                self.artifact_start_tag = None
                return artifact_xml + await self._process_normal_buffer()
        
        # Still waiting for closing tag - keep buffering
        return ""

    def _enrich_email_attachments(self, content: dict[str, Any]) -> dict[str, Any]:
        """Enrich email_draft attachments with file metadata from conversation.
        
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
                    "name": att,
                    "size": meta.get("size", 0),
                    "type": meta.get("type", ""),
                })
            elif isinstance(att, dict):
                # Already an object, ensure it has size and type
                if "name" in att:
                    meta = metadata_lookup.get(att["name"], {})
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
        
        If the XML includes an `id` attribute (e.g., `<email_draft id="art_abc123">`),
        the agent is signaling it wants to update an existing artifact. Otherwise,
        a new artifact is created with a backend-assigned ID.
        
        Returns:
            The artifact reference string [artifact:type:id]
        """
        # Check if artifact has an id attribute (agent is updating an existing artifact)
        id_match = re.search(r'id=["\']([^"\']+)["\']', artifact_xml)
        existing_id = id_match.group(1) if id_match else None
        
        # Parse the artifact content
        content = parse_artifact_xml(self.artifact_type, artifact_xml)
        
        # Enrich email_draft attachments with file sizes
        if self.artifact_type == "email_draft":
            content = self._enrich_email_attachments(content)
        
        if existing_id:
            # Agent is updating an existing artifact
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=existing_id,
                content=content,
                updated_by_message_id=self.message_id,
            )
            if artifact:
                return f"[artifact:{self.artifact_type}:{artifact.artifact_id}]"
            else:
                logger.warning(f"Artifact {existing_id} not found for update, creating new")
        
        # Create new artifact
        artifact = await ArtifactService.create_artifact(
            conversation_id=self.conversation_id,
            artifact_type=self.artifact_type,
            content=content,
            created_by_message_id=self.message_id,
        )
        
        return f"[artifact:{self.artifact_type}:{artifact.artifact_id}]"

    async def flush(self) -> str:
        """Flush any remaining buffer content.
        
        Call this at the end of the stream to emit any remaining content.
        
        Returns:
            Any remaining buffer content
        """
        if self.in_artifact:
            # Stream ended with incomplete artifact - emit raw
            logger.warning(f"Stream ended with incomplete {self.artifact_type} artifact")
            output = self.buffer
            self.buffer = ""
            self.in_artifact = False
            self.artifact_type = None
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
