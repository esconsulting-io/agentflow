"""
Knowledge tool registration utilities for agents.
Simplified to use universal UniversalStageChunk for consistency.
"""
from typing import Optional, List, Dict, Any, AsyncGenerator, Union
from framework.tools.base_tool import BaseTool
from framework.models.enums import UniversalStatus, VisualTreatment, ChunkType
from framework.models.stream_models import UniversalStageChunk, create_universal_stage_chunk, create_execution_context
from framework.models.enums import ExecutionType
import uuid
from framework.agents.capabilities.knowledge.base import Document
from framework.agents.capabilities.knowledge.registry import KnowledgeBaseRegistry
from framework.tools.decorators import ToolRegistrationBuilder


async def knowledge_search(
    query: str,
    top_k: int = 5,
    tool_call_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    message_id: Optional[str] = None,
    invoking_agent_call_id: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[Union[UniversalStageChunk, List[Document]], None]:
    """
    Search configured knowledge bases for relevant information.
    
    Args:
        query: Search query string
        top_k: Maximum number of results to return
        tool_call_id: Tool call ID for progress tracking
        conversation_id: Conversation ID for context
        message_id: Message ID for context
        invoking_agent_call_id: Agent call ID for context
        
    Yields:
        Progress chunks and final results
    """
    if not tool_call_id:
        tool_call_id = f"knowledge_search_{uuid.uuid4().hex[:8]}"
    
    # Create execution context
    execution_context = create_execution_context(
        conversation_id=conversation_id or f"conv_{uuid.uuid4().hex[:8]}",
        message_id=message_id or f"msg_{uuid.uuid4().hex[:8]}",
        agent_name="knowledge_search",
        execution_type=ExecutionType.TOOL,
        call_id=tool_call_id,
        root_call_id=invoking_agent_call_id or tool_call_id
    )
    
    try:
        # Start search
        yield create_universal_stage_chunk(
            chunk_phase=ChunkType.STAGE_START,
            stage_type="tool_call",
            stage_id=tool_call_id,
            execution_context=execution_context,
            content="Searching knowledge bases...",
            tool_name="knowledge_search",
            tool_call_id=tool_call_id,
            source="tool"
        )
        
        # Get all knowledge managers
        managers = KnowledgeBaseRegistry.all_managers()
        if not managers:
            yield create_universal_stage_chunk(
                chunk_phase=ChunkType.STAGE_END,
                stage_type="tool_call",
                stage_id=tool_call_id,
                execution_context=execution_context,
                final_content="No knowledge bases configured",
                result=[],
                tool_name="knowledge_search",
                tool_call_id=tool_call_id,
                source="tool"
            )
            return
        
        # Progress update
        yield create_universal_stage_chunk(
            chunk_phase=ChunkType.STAGE_CONTENT,
            stage_type="tool_call",
            stage_id=tool_call_id,
            execution_context=execution_context,
            content=f"Searching {len(managers)} knowledge base(s)...",
            tool_name="knowledge_search",
            tool_call_id=tool_call_id,
            source="tool"
        )
        
        # Search all knowledge bases
        all_documents = []
        for manager in managers:
            try:
                # Note: This assumes manager.search returns documents directly
                # If it returns an async generator, we'd need to handle that differently
                documents = await manager.search(query, top_k=top_k)
                if isinstance(documents, list):
                    all_documents.extend(documents)
            except Exception as e:
                # Continue with other managers if one fails
                continue
        
        # Sort by relevance and limit results
        all_documents.sort(key=lambda doc: getattr(doc, 'score', 0), reverse=True)
        final_results = all_documents[:top_k]
        
        # Complete search
        yield create_universal_stage_chunk(
            chunk_phase=ChunkType.STAGE_END,
            stage_type="tool_call",
            stage_id=tool_call_id,
            execution_context=execution_context,
            final_content=f"Found {len(final_results)} relevant documents",
            result=final_results,
            tool_name="knowledge_search",
            tool_call_id=tool_call_id,
            source="tool"
        )
        
    except Exception as e:
        # Error in search
        from framework.models.stream_models import create_universal_error_chunk
        yield create_universal_error_chunk(
            execution_context=execution_context,
            error_message=f"Knowledge search failed: {str(e)}",
            error_type="KnowledgeSearchError",
            metadata={
                "tool_name": "knowledge_search",
                "tool_call_id": tool_call_id,
                "query": query
            }
        )


def register_knowledge_search_tool() -> BaseTool:
    """Register the knowledge_search tool."""
    builder = ToolRegistrationBuilder(knowledge_search)
    builder.with_name("knowledge_search").with_description(
        "Searches configured knowledge bases for relevant information."
    )
    registration = builder.build()
    return BaseTool(
        name=registration['name'], 
        description=registration['description'], 
        func=registration['func'], 
        args_schema=registration['args_schema']
    ) 