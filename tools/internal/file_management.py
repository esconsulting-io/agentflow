"""
File Management Tools.

Tools for agents to interact with uploaded file attachments.
"""

from typing import Dict, Any, Optional

from framework.decorators import tool
from framework.tools.tool import Tool
from framework.attachments import get_attachment_content, search_attachment_files
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class SearchFilesTool(Tool):
    """Tool for searching uploaded files by name, type, or conversation."""
    
    def __init__(self):
        super().__init__(
            name="search_files",
            description="Search uploaded files by name, type, or conversation to find relevant attachments",
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string", 
                        "description": "Search query for file names (optional)"
                    },
                    "file_type": {
                        "type": "string", 
                        "description": "Filter by file type (.pdf, .csv, .txt, .docx, etc.)"
                    },
                    "conversation_id": {
                        "type": "string", 
                        "description": "Filter by conversation ID"
                    },
                    "limit": {
                        "type": "integer", 
                        "description": "Maximum number of results to return",
                        "default": 10
                    }
                },
                "required": []
            }
        )
    
    async def _execute(
        self, 
        query: str = "", 
        file_type: str = "", 
        conversation_id: str = "", 
        limit: int = 10,
        **kwargs
    ) -> str:
        """Search for uploaded files matching the criteria."""
        
        try:
            # Extract agent_id from context if available
            context = kwargs.get('_context', {})
            agent_id = context.get('agent_id', '')
            
            # Search attachments
            results = search_attachment_files(
                query=query,
                file_type=file_type,
                conversation_id=conversation_id,
                agent_id=agent_id,
                limit=limit
            )
            
            if not results:
                if query or file_type or conversation_id:
                    return f"No files found matching your criteria. Search parameters: query='{query}', file_type='{file_type}', conversation_id='{conversation_id}'"
                else:
                    return "No files have been uploaded yet."
            
            # Format results
            result_lines = [f"Found {len(results)} file(s):\n"]
            
            for i, file_info in enumerate(results, 1):
                result_lines.append(
                    f"{i}. **{file_info['original_name']}** ({file_info['file_type']})\n"
                    f"   File ID: `{file_info['file_id']}`\n"
                    f"   Size: {file_info['file_size']:,} bytes, "
                    f"~{file_info['estimated_tokens']:,} tokens\n"
                    f"   Summary: {file_info['summary']}\n"
                    f"   Uploaded: {file_info['uploaded_at'][:19].replace('T', ' ')}\n"
                )
            
            return "\n".join(result_lines)
            
        except Exception as e:
            logger.error(f"Error searching files: {e}")
            return f"Error searching files: {str(e)}"


# Note: Attachment file reading is now handled by the enhanced read_file tool in tools/basic/file_operations.py
# which supports both filesystem paths and attachment UUIDs in a unified interface.


class ReadFileTool(Tool):
    """DEPRECATED: Tool for reading the full content of an uploaded file by its ID."""
    
    def __init__(self):
        super().__init__(
            name="read_file_deprecated", 
            description="DEPRECATED: Use read_uploaded_file instead",
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string", 
                        "description": "The file ID to read (obtain from search_files)"
                    }
                },
                "required": ["file_id"]
            }
        )
    
    async def _execute(self, file_id: str, **kwargs) -> str:
        """Read and return the full content of a file."""
        
        try:
            # Get file content
            file_content = await get_attachment_content(file_id)
            
            if not file_content:
                return f"File with ID '{file_id}' not found. Use search_files to find available files."
            
            metadata = file_content['metadata']
            content = file_content['content']
            
            # Verify access (basic check - could be enhanced with proper authorization)
            context = kwargs.get('_context', {})
            agent_id = context.get('agent_id', '')
            
            if agent_id and metadata.get('agent_id') != agent_id:
                return f"Access denied: File belongs to a different agent."
            
            # Format the response with metadata and content
            result_parts = [
                f"**File:** {metadata['original_name']} ({metadata['file_type']})",
                f"**Size:** {metadata['file_size']:,} bytes",
                f"**Uploaded:** {metadata['uploaded_at'][:19].replace('T', ' ')}",
                f"**Summary:** {content['summary']}",
                f"**Estimated Tokens:** {metadata['estimated_tokens']:,}",
                "",
                "**Content:**",
                content['text']
            ]
            
            return "\n".join(result_parts)
            
        except Exception as e:
            logger.error(f"Error reading file {file_id}: {e}")
            return f"Error reading file: {str(e)}"


class ListFileTypesTool(Tool):
    """Tool for listing supported file types for uploads."""
    
    def __init__(self):
        super().__init__(
            name="list_file_types",
            description="List the supported file types that can be uploaded and processed",
            parameters={
                "type": "object",
                "properties": {},
                "required": []
            }
        )
    
    async def _execute(self, **kwargs) -> str:
        """List supported file types."""
        
        from framework.models.enums import FileType
        
        supported_types = FileType.get_supported_extensions()
        
        type_descriptions = {
            ".txt": "Plain text files",
            ".pdf": "PDF documents (text extraction)",
            ".csv": "Comma-separated values (converted to markdown tables)",
            ".docx": "Microsoft Word documents (text extraction)",
            ".xlsx": "Microsoft Excel spreadsheets (converted to markdown tables)",
            ".json": "JSON data files (formatted for readability)",
            ".jpg": "JPEG images (basic metadata - vision analysis coming soon)",
            ".jpeg": "JPEG images (basic metadata - vision analysis coming soon)",
            ".png": "PNG images (basic metadata - vision analysis coming soon)",
            ".webp": "WebP images (basic metadata - vision analysis coming soon)"
        }
        
        result_lines = [
            "**Supported File Types for Upload:**\n",
            "The following file types can be uploaded and processed:\n"
        ]
        
        for file_type in supported_types:
            description = type_descriptions.get(file_type, "Supported file type")
            result_lines.append(f"• **{file_type}**: {description}")
        
        result_lines.extend([
            "",
            "**Size Limits:**",
            "• Maximum file size: 5MB",
            "• Maximum context tokens: 50,000 tokens per file",
            "",
            "**Notes:**",
            "• Files are parsed into text content for AI processing",
            "• Images currently show metadata only (vision analysis coming soon)",
            "• Large spreadsheets show preview rows with full schema information"
        ])
        
        return "\n".join(result_lines) 