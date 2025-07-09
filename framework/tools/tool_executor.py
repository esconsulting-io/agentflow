# """
# agent-server/framework/conversation/tool_executor.py

# This module provides the core tool execution functionality for the agent framework.
# It handles both standard tools and sub-agents.

# Key Features:
# 1. Tool Execution

# 2. Progress Streaming

# 3. Sub-Agent Support

# 4. Result Handling

# Usage:
#     # Standard tool execution
#     tool_response = await tool_executor.execute_tool()

#     # Sub-agent execution (same interface)
#     sub_agent_response = await tool_executor.execute_tool()

# Important Notes:
# - Tools can emit progress updates via MessageChunk
# - Sub-agents inherit stream handler from parent agent
# - ToolExecutor handles both standard and sub-agent progress
# - Client can distinguish progress source via call_id and execution metadata
# """

# import asyncio
# import json
# import uuid
# from collections.abc import AsyncGenerator
# from typing import TYPE_CHECKING, Any, Dict, List, Optional
# import inspect
# from datetime import datetime, timedelta
# from pydantic import ValidationError

# from config.error_handling import (
#     ToolError,
#     ToolExecutionError,
#     ToolNotFoundError,
#     ToolValidationError,
#     ToolRetryFailedError
# )

# # Framework imports
# from framework.streaming.enhanced_logger import get_logger
# from framework.models.enums import ExecutionType, ChunkStage, ChunkState, ChunkStatus, VisualTreatment
# from framework.models.core_models import ToolResponse, ToolRequest, ErrorInfo, RetryStrategy
# from framework.models.stream_models import (
#     MessageChunk, 
#     ExecutionContext,
#     create_error_chunk,
#     get_next_sequence_id
# )
# from framework.utils.serialization import serialize_tool_result
# from framework.llm.retry_manager import RetryManager

# # Import progress context management
# from framework.streaming.progress import set_tool_execution_context, clear_tool_execution_context

# # Type checking imports
# if TYPE_CHECKING:
#     from .base_tool import BaseTool

# DEFAULT_TOOL_TIMEOUT = 360.0  # Default timeout for tool execution in seconds

# class ToolExecutor:
#     """
#     Tool executor.
    
#     Key features:
#     - Direct streaming 
#     - Enables direct tool invocation
#     - Handles retry, cancellation, and timeout for tool executions.
#     """
    
#     def __init__(self, tool_manager, stream_handler=None):
#         """
#         Initialize tool executor.
        
#         Args:
#             tool_manager: ToolManager instance for tool access
#             stream_handler: Optional stream handler for chunk output
#         """
#         self.tool_manager = tool_manager
#         self.stream_handler = stream_handler
#         self.logger = get_logger()
        
#         # Track tool start times for duration calculation
#         self._tool_start_times: Dict[str, datetime] = {}

#     async def _stream_chunk(self, chunk: MessageChunk) -> None:
#         """Stream a chunk with sequence ID assignment."""
#         if self.stream_handler:
#             # Assign sequence ID and timestamp when actually streaming
#             chunk.sequence_id = get_next_sequence_id()
#             chunk.timestamp = datetime.utcnow()
#             await self.stream_handler(chunk)

#     def _record_tool_start(self, tool_call_id: str) -> None:
#         """Record tool start time for duration calculation."""
#         self._tool_start_times[tool_call_id] = datetime.utcnow()

#     def _get_call_duration(self, tool_call_id: str) -> Optional[int]:
#         """Get call duration in milliseconds, or None if no start time recorded."""
#         start_time = self._tool_start_times.get(tool_call_id)
#         if not start_time:
#             return None
        
#         end_time = datetime.utcnow()
#         duration_ms = int((end_time - start_time).total_seconds() * 1000)
        
#         # Clean up start time record
#         self._tool_start_times.pop(tool_call_id, None)
        
#         return duration_ms

#     def _validate_tool_arguments(
#         self, tool_name: str, args_str: str
#     ) -> tuple[dict[str, Any] | None, ToolError | None]:
#         """Parse and validate tool arguments."""
#         tool = self.tool_manager.get_tool(tool_name)
#         if not tool:
#             return None, ToolNotFoundError(f"Tool '{tool_name}' not found", tool_name)
        
#         try:
#             args = json.loads(args_str) if args_str else {}
#             if tool.args_schema:
#                 validated = tool.args_schema.model_validate(args)
#                 return validated.model_dump(), None
#             return args, None
#         except (json.JSONDecodeError, ValidationError) as e:
#             return None, ToolValidationError(f"Invalid arguments for '{tool_name}': {e}", tool_name)

#     async def execute_tool(
#         self,
#         tool_name: str,
#         llm_tool_call_id: str,
#         args_str: str,
#         conversation_id: str,
#         message_id: str,
#         agent_call_id: str,
#         agent_root_call_id: str,
#         invoking_agent_name: str,
#     ) -> ToolResponse:
#         self.logger.debug(f"Executing tool: {tool_name} (LLM ID: {llm_tool_call_id}) for agent_call_id: {agent_call_id} by agent: {invoking_agent_name}")
        
#         # Get tool instance and validate arguments first
#         tool_instance = self.tool_manager.get_tool(tool_name)
#         if not tool_instance:
#             err_msg = f"Tool '{tool_name}' not found in agent's tool manager."
#             self.logger.error(err_msg, extra={"tool_name": tool_name, "llm_tool_call_id": llm_tool_call_id})
#             return ToolResponse(
#                 name=tool_name,
#                 call_id=llm_tool_call_id,
#                 error=ErrorInfo(message=err_msg, type="ToolNotFoundError")
#             )
        
#         validated_args, validation_error = self._validate_tool_arguments(
#             tool_name=tool_name, args_str=args_str
#         )
        
#         if validation_error:
#             return ToolResponse(
#                 name=tool_name,
#                 call_id=llm_tool_call_id,
#                 error=ErrorInfo(
#                     message=validation_error.message,
#                     type=type(validation_error).__name__,
#                     details=validation_error.details
#                 )
#             )

#         if validated_args is None:
#             err_msg = f"Tool '{tool_name}' validation failed unexpectedly."
#             self.logger.error(err_msg)
#             return ToolResponse(
#                 name=tool_name,
#                 call_id=llm_tool_call_id,
#                 error=ErrorInfo(message=err_msg, type="ToolValidationError")
#             )

#         # Create ExecutionContext once after successful validation
#         execution_type = tool_instance.callable_type if hasattr(tool_instance, 'callable_type') else ExecutionType.TOOL
#         execution_context = ExecutionContext.create(
#             conversation_id=conversation_id,
#             message_id=message_id,
#             call_type=execution_type,
#             call_name=tool_name,
#             call_id=llm_tool_call_id,
#             root_call_id=agent_root_call_id,
#             parent_call_id=agent_call_id
#         )

#         final_result_for_agent_history: Any = None

#         # Set execution context for progress tracking and tool composition
#         progress_context = {
#             "conversation_id": conversation_id,
#             "message_id": message_id,
#             "llm_tool_call_id": llm_tool_call_id,
#             "root_call_id": agent_root_call_id,
#             "parent_call_id": agent_call_id,
#             "tool_name": tool_name,
#             "invoking_agent_name": invoking_agent_name,
#             "tool_executor": self  # Enable tool composition via call_tool()
#         }
#         set_tool_execution_context(progress_context)

#         try:
#             # Record start time for duration calculation
#             self._record_tool_start(llm_tool_call_id)
            
#             # Emit appropriate start chunks based on execution type
#             # Skip for sub-agents - they handle their own container emission
#             if tool_instance.callable_type != ExecutionType.SUB_AGENT:
#                 await self._emit_start_chunks(tool_instance, tool_name, execution_context, validated_args)
            
#             # Execute the tool - direct for sub-agents, proper interface for regular tools
#             if tool_instance.callable_type == ExecutionType.SUB_AGENT:
#                 # Sub-agents: Call wrapper function directly with framework parameters
#                 self.logger.info(f"Executing sub-agent '{tool_name}' via wrapper function")
                
#                 # Add framework parameters that the sub-agent wrapper expects
#                 sub_agent_args = validated_args.copy()
#                 sub_agent_args.update({
#                     "parent_call_id": execution_context.call_id,
#                     "message_id": execution_context.message_id,
#                     "conversation_id": execution_context.conversation_id,
#                 })
                
#                 # Call the sub-agent wrapper function and get AsyncGenerator
#                 result = tool_instance.func(**sub_agent_args)
#             else:
#                 # Regular tools: Use proper BaseTool.execute interface
#                 self.logger.info(f"Executing regular tool '{tool_name}' with simple retry support")
                
#                 max_retries = 2  # Simple retry logic
#                 last_exception = None
                
#                 for attempt in range(max_retries + 1):
#                     try:
#                         result = await tool_instance.execute(
#                             args=validated_args,
#                             conversation_id=execution_context.conversation_id,
#                             message_id=execution_context.message_id,
#                             invoking_agent_call_id=execution_context.call_id,
#                             llm_tool_call_id=llm_tool_call_id,
#                             stream=tool_instance.streams_content,
#                             invoking_agent_name=execution_context.call_name,
#                             root_call_id=execution_context.root_call_id,
#                             call_type=execution_context.call_type
#                         )
#                         break  # Success, exit retry loop
#                     except Exception as e:
#                         last_exception = e
#                         if attempt < max_retries:
#                             self.logger.warning(f"Tool '{tool_name}' failed on attempt {attempt + 1}/{max_retries + 1}: {e}. Retrying...")
#                             await asyncio.sleep(0.5)  # Brief delay between retries
#                         else:
#                             self.logger.error(f"Tool '{tool_name}' failed after {max_retries + 1} attempts: {e}")
#                             raise last_exception

#             # Process result based on tool type
#             final_result_for_agent_history = await self._process_tool_result(
#                 result, tool_instance, tool_name, llm_tool_call_id, execution_context
#             )
            
#             # Emit appropriate result chunks for all tools (including sub-agents)
#             await self._emit_result_chunks(tool_instance, tool_name, execution_context, final_result_for_agent_history)
            
#             # Emit appropriate end chunks based on execution type
#             # Skip for sub-agents - they handle their own container emission
#             if tool_instance.callable_type != ExecutionType.SUB_AGENT:
#                 await self._emit_end_chunks(tool_instance, execution_context, llm_tool_call_id, final_result_for_agent_history)

#         except Exception as e:
#             # Calculate duration even for failed tools for analytics
#             duration_ms = self._get_call_duration(llm_tool_call_id)
            
#             # Stream error end chunk with duration
#             if self.stream_handler:
#                 error_end_chunk = MessageChunk.from_context(
#                     context=execution_context,
#                     stage=ChunkStage.END,
#                     state=ChunkState.COMPLETE,
#                     status=ChunkStatus.ERROR,
#                     display_config=self._get_end_chunk_config(tool_instance, duration_ms)
#                 )
#                 await self._stream_chunk(error_end_chunk)
            
#             return ToolResponse(
#                 name=tool_name,
#                 call_id=llm_tool_call_id,
#                 error=ErrorInfo(message=str(e), type=type(e).__name__)
#             )

#         finally:
#             # Clear execution context after tool execution
#             clear_tool_execution_context()

#         return ToolResponse(
#             name=tool_name,
#             call_id=llm_tool_call_id,
#             result=final_result_for_agent_history
#         )

#     async def _emit_start_chunks(
#         self, 
#         tool_instance: 'BaseTool', 
#         tool_name: str, 
#         execution_context: ExecutionContext,
#         validated_args: Dict[str, Any]
#     ) -> None:
#         """Emit appropriate start chunks based on tool type."""
#         if not self.stream_handler:
#             return
            
#         is_sub_agent = tool_instance.callable_type == ExecutionType.SUB_AGENT
        
#         # Get tool configuration
#         tool_container_icon = getattr(tool_instance, 'icon', None) or "beaker"
#         if is_sub_agent:
#             # For sub-agents, check if they have agent configuration with icon
#             if hasattr(tool_instance, 'func') and hasattr(tool_instance.func, '__self__'):
#                 agent_instance = tool_instance.func.__self__
#                 if hasattr(agent_instance, 'config') and hasattr(agent_instance.config, 'icon'):
#                     tool_container_icon = agent_instance.config.icon or tool_container_icon
#             container_title = tool_name.title()
#         else:
#             container_title = tool_name.title()
        
#         # Emit start chunk - minimal for sub-agents, full for tools
#         start_chunk = MessageChunk.from_context(
#             context=execution_context,
#             stage=ChunkStage.START,
#             state=ChunkState.ACTIVE,
#             display_config={
#                 "type": "sub_agent_container" if is_sub_agent else "tool_container",
#                 "title": container_title,
#                 "icon": tool_container_icon,
#                 "expandable": True,
#                 "start_expanded": False,
#                 "minimal": is_sub_agent  # Signal minimal display for sub-agents
#             }
#         )
#         await self._stream_chunk(start_chunk)
        
#         # Emit input chunks for both regular tools and sub-agents
#         input_content = ToolRequest(
#             name=tool_name,
#             arguments=validated_args,
#             call_id=execution_context.call_id,
#             parent_call_id=execution_context.parent_call_id,
#             conversation_id=execution_context.conversation_id
#         )
        
#         input_chunk = MessageChunk.from_context(
#             context=execution_context,
#             stage=ChunkStage.INPUT,
#             state=ChunkState.ACTIVE,
#             content=input_content.model_dump(),
#             display_config={
#                 "type": "json",
#                 "title": f"{tool_name.title()} Input",
#                 "icon": "document_text",
#                 "expandable": True,
#                 "start_expanded": False,
#                 "show_header": True
#             }
#         )
#         await self._stream_chunk(input_chunk)

#     async def _process_tool_result(
#         self,
#         result: Any,
#         tool_instance: 'BaseTool',
#         tool_name: str,
#         llm_tool_call_id: str,
#         execution_context: ExecutionContext
#     ) -> Any:
#         """Process tool result based on tool type."""
#         if tool_instance.callable_type == ExecutionType.SUB_AGENT:
#             # Sub-agents handle their own streaming - extract final result
#             if inspect.isasyncgen(result):
#                 return await self._process_sub_agent_result(result, tool_instance, tool_name, llm_tool_call_id)
#             else:
#                 return result
#         else:
#             # Regular tools get full tool executor treatment
#             if inspect.isasyncgen(result):
#                 return await self._process_streaming_result(result, tool_instance, tool_name, llm_tool_call_id, execution_context)
#             else:
#                 self.logger.info(f"Tool '{tool_name}' returned direct result. Type: {type(result)}")
#                 return result

#     async def _emit_result_chunks(
#         self,
#         tool_instance: 'BaseTool',
#         tool_name: str,
#         execution_context: ExecutionContext,
#         final_result: Any
#     ) -> None:
#         """Emit appropriate result chunks based on tool type."""
#         if not self.stream_handler:
#             return
            
#         # Only emit result chunks for regular tools
#         # Sub-agents handle their own result display
#         if tool_instance.callable_type == ExecutionType.TOOL:
#             # For special display handling, we'll pass the raw result to avoid JSON serialization
#             # For regular tools, we still serialize for conversation history
#             if tool_name in ["deep_research", "retrieval"]:
#                 # Don't serialize - pass raw result for special display handling
#                 result_content = ToolResponse(
#                     name=tool_name,
#                     call_id=execution_context.call_id,
#                     result=final_result  # Raw result for display transformation
#                 )
#             else:
#                 # Regular tools - serialize for JSON display
#                 tool_end_result_display = serialize_tool_result(final_result)
#                 result_content = ToolResponse(
#                     name=tool_name,
#                     call_id=execution_context.call_id,
#                     result=tool_end_result_display
#                 )
            
#             # Special handling for deep_research tool - route to RichAssetDisplay
#             if tool_name == "deep_research":
#                 # Transform the result into website assets format for RichAssetDisplay
#                 assets = []
                
#                 # Extract source URLs from the research result
#                 if isinstance(final_result, dict):
#                     # First, try to get URLs from sources (legacy format)
#                     sources = final_result.get("sources", [])
#                     for source in sources:
#                         if isinstance(source, dict) and source.get("url"):
#                             asset = {
#                                 "type": "website",
#                                 "url": source["url"],
#                                 "title": source.get("title", "Research Source"),
#                                 "domain": source.get("domain", ""),
#                                 "description": source.get("summary", ""),
#                                 "confidence": source.get("confidence_score", 0.8),
#                                 "metadata": {
#                                     "search_query": source.get("search_query", ""),
#                                     "result_rank": source.get("result_rank", 1)
#                                 }
#                             }
#                             assets.append(asset)
                    
#                     # If no URLs found in sources, extract from detailed_findings and research_metadata
#                     if not assets:
#                         # Method 1: Extract URLs from content in sources array
#                         import re
#                         url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+'
                        
#                         for i, source in enumerate(sources):
#                             if isinstance(source, dict):
#                                 content = source.get("content", "")
#                                 urls_in_content = re.findall(url_pattern, content)
                                
#                                 for j, url in enumerate(urls_in_content[:3]):  # Limit to 3 URLs per source
#                                     try:
#                                         from urllib.parse import urlparse
#                                         parsed = urlparse(url)
#                                         domain = parsed.netloc.replace('www.', '')
#                                     except:
#                                         domain = url.split('/')[2] if '/' in url else url
                                    
#                                     asset = {
#                                         "type": "website",
#                                         "url": url,
#                                         "title": f"Source from {source.get('query_used', 'Research')}",
#                                         "domain": domain,
#                                         "description": content[:200] + "..." if len(content) > 200 else content,
#                                         "confidence": 0.8,
#                                         "metadata": {
#                                             "search_query": source.get("query_used", ""),
#                                             "result_rank": source.get("result_rank", i + 1),
#                                             "iteration": source.get("iteration", 1)
#                                         }
#                                     }
#                                     assets.append(asset)
                    
#                     # Method 2: Also check for source_urls in research metadata
#                     research_metadata = final_result.get("research_metadata", {})
#                     source_urls = research_metadata.get("source_urls", [])
                    
#                     # Add any additional URLs not already in assets
#                     existing_urls = {asset["url"] for asset in assets}
#                     for i, url in enumerate(source_urls):
#                         if url not in existing_urls:
#                             # Extract domain from URL
#                             try:
#                                 from urllib.parse import urlparse
#                                 parsed = urlparse(url)
#                                 domain = parsed.netloc.replace('www.', '')
#                             except:
#                                 domain = url.split('/')[2] if '/' in url else url
                            
#                             asset = {
#                                 "type": "website",
#                                 "url": url,
#                                 "title": f"Research Source {i+1}",
#                                 "domain": domain,
#                                 "description": "Source discovered during research",
#                                 "confidence": 0.7,
#                                 "metadata": {
#                                     "from_metadata": True
#                                 }
#                             }
#                             assets.append(asset)
                
#                 display_config = {
#                     "type": "web_search_results",
#                     "title": f"{tool_name.title()} Results",
#                     "icon": "globe",
#                     "expandable": True,
#                     "start_expanded": True,
#                     "show_header": True,
#                     "assets": assets
#                 }
#             elif tool_name == "retrieval":
#                 # Special handling for retrieval tool - format for KnowledgeResultsContent
#                 knowledge_documents = []
                
#                 # Extract document data from the retrieval result
#                 if isinstance(final_result, dict):
#                     # Get documents from the retrieval result
#                     documents = final_result.get("documents", [])
#                     for doc in documents:
#                         if isinstance(doc, dict):
#                             # Extract filename and source information
#                             filename = doc.get("filename", "Unknown Document")
#                             source = doc.get("source", "")
#                             content = doc.get("content", "")
#                             score = doc.get("score", 0.0)
                            
#                             # Determine file type from source with proper icons
#                             file_extension = ""
#                             file_type_name = "Document"
#                             file_icon = "document_text"
                            
#                             if source:
#                                 if source.endswith('.pdf'):
#                                     file_extension = ".pdf"
#                                     file_type_name = "PDF"
#                                     file_icon = "document_text"  # Use document_text for PDFs
#                                 elif source.endswith(('.doc', '.docx')):
#                                     file_extension = ".docx"
#                                     file_type_name = "Word Document"
#                                     file_icon = "document_text"  # Use document_text for Word docs
#                                 elif source.endswith('.txt'):
#                                     file_extension = ".txt"
#                                     file_type_name = "Text File"
#                                     file_icon = "document_text"  # Use document_text for text files
#                                 elif source.endswith('.md'):
#                                     file_extension = ".md"
#                                     file_type_name = "Markdown"
#                                     file_icon = "code_bracket"  # Use code_bracket for markdown
#                                 elif source.endswith(('.html', '.htm')):
#                                     file_extension = ".html"
#                                     file_type_name = "HTML"
#                                     file_icon = "code_bracket"  # Use code_bracket for HTML
#                                 elif source.endswith('.json'):
#                                     file_extension = ".json"
#                                     file_type_name = "JSON"
#                                     file_icon = "code_bracket"  # Use code_bracket for JSON
#                                 elif source.endswith(('.csv', '.xlsx')):
#                                     file_extension = ".csv"
#                                     file_type_name = "Spreadsheet"
#                                     file_icon = "table_cells"  # Use table_cells for spreadsheets
#                                 else:
#                                     file_extension = ".txt"
#                                     file_type_name = "Document"
#                                     file_icon = "document_text"
                            
#                             # Create KnowledgeDocument format
#                             knowledge_doc = {
#                                 "content": content,
#                                 "source": source,
#                                 "filename": filename,
#                                 "score": score,
#                                 "file_type": {
#                                     "extension": file_extension,
#                                     "icon": file_icon,
#                                     "type_name": file_type_name
#                                 },
#                                 "chunk_info": {
#                                     "chunk_number": 1,  # Could be enhanced if backend provides this
#                                     "total_chunks": 1
#                                 }
#                             }
#                             knowledge_documents.append(knowledge_doc)
                    
#                     # Create KnowledgeResults format
#                     knowledge_results = {
#                         "documents": knowledge_documents,
#                         "doc_count": len(knowledge_documents),
#                         "source_count": len(set(doc["source"] for doc in knowledge_documents if doc["source"])),
#                         "sources": list(set(doc["source"] for doc in knowledge_documents if doc["source"])),
#                         "total_found": len(knowledge_documents),
#                         "knowledge_bases_searched": final_result.get("knowledge_bases_searched", ["Default KB"])
#                     }
                    
#                     # If no documents found, check for system messages
#                     if not knowledge_documents and final_result.get("message"):
#                         knowledge_results["message"] = final_result.get("message")
#                 else:
#                     # Default empty results
#                     knowledge_results = {
#                         "documents": [],
#                         "doc_count": 0,
#                         "source_count": 0,
#                         "sources": [],
#                         "total_found": 0,
#                         "knowledge_bases_searched": ["Default KB"]
#                     }
                
#                 # Override final_result for proper serialization
#                 final_result = knowledge_results
                
#                 display_config = {
#                     "type": "knowledge_results",
#                     "title": f"{tool_name.title()} Results",
#                     "icon": "document-text",
#                     "expandable": True,
#                     "start_expanded": True,
#                     "show_header": True
#                 }
#             else:
#                 # Default handling for other tools
#                 display_config = {
#                     "type": "json",
#                     "title": f"{tool_name.title()} Results",
#                     "icon": "check_circle",
#                     "expandable": True,
#                     "start_expanded": False,
#                     "show_header": True
#                 }
            
#             result_chunk = MessageChunk.from_context(
#                 context=execution_context,
#                 stage=ChunkStage.RESULT,
#                 state=ChunkState.COMPLETE,
#                 status=ChunkStatus.SUCCESS,
#                 content=result_content.model_dump(),
#                 display_config=display_config
#             )
#             await self._stream_chunk(result_chunk)

#     async def _emit_end_chunks(
#         self,
#         tool_instance: 'BaseTool',
#         execution_context: ExecutionContext,
#         llm_tool_call_id: str,
#         final_result: Any = None
#     ) -> None:
#         """Emit appropriate end chunks based on tool type."""
#         if not self.stream_handler:
#             return
            
#         # Import progress helper for container cleanup
#         from framework.streaming.progress import _emit_progress_container_end_chunks
        
#         # Emit END chunks for any active progress containers first
#         progress_end_chunks = _emit_progress_container_end_chunks()
#         for chunk in progress_end_chunks:
#             await self._stream_chunk(chunk)
            
#         duration_ms = self._get_call_duration(llm_tool_call_id)
        
#         # Determine status based on final result
#         status = self._determine_completion_status(final_result)
        
#         end_chunk = MessageChunk.from_context(
#             context=execution_context,
#             stage=ChunkStage.END,
#             state=ChunkState.COMPLETE,
#             status=status,
#             display_config=self._get_end_chunk_config(tool_instance, duration_ms)
#         )
#         await self._stream_chunk(end_chunk)

#     def _determine_completion_status(self, final_result: Any) -> ChunkStatus:
#         """Determine the appropriate completion status based on the final result."""
#         if final_result is None:
#             return ChunkStatus.SUCCESS
        
#         # Check if result is a dictionary with status information
#         if isinstance(final_result, dict):
#             # Check for explicit status field
#             status_field = final_result.get('status', '').lower()
#             if status_field:
#                 if 'error' in status_field or 'fail' in status_field:
#                     return ChunkStatus.ERROR
#                 elif 'warning' in status_field or 'warn' in status_field:
#                     return ChunkStatus.WARNING
#                 elif 'partial' in status_field:
#                     return ChunkStatus.PARTIAL
#                 elif 'success' in status_field or 'complete' in status_field:
#                     return ChunkStatus.SUCCESS
            
#             # Check for error indicators
#             if final_result.get('error') or final_result.get('error_type'):
#                 return ChunkStatus.ERROR
            
#             # Check for warning indicators
#             if (final_result.get('warnings') or 
#                 final_result.get('warning_count') or
#                 final_result.get('issues')):
#                 return ChunkStatus.WARNING
            
#             # Check for partial result indicators
#             if (final_result.get('partial') or 
#                 final_result.get('incomplete') or
#                 final_result.get('partial_results')):
#                 return ChunkStatus.PARTIAL
        
#         # Default to success for all other cases
#         return ChunkStatus.SUCCESS

#     def _get_end_chunk_config(self, tool_instance: 'BaseTool', duration_ms: Optional[int]) -> Dict[str, Any]:
#         """Get end chunk configuration based on tool type."""
#         is_sub_agent = tool_instance.callable_type == ExecutionType.SUB_AGENT
        
#         return {
#             "type": "sub_agent_container" if is_sub_agent else "tool_container",
#             "duration_ms": duration_ms,
#             "minimal": is_sub_agent
#         }

#     async def _process_streaming_result(
#         self,
#         result: AsyncGenerator,
#         tool_instance: 'BaseTool',
#         tool_name: str,
#         llm_tool_call_id: str,
#         execution_context: ExecutionContext
#     ) -> Any:
#         """Process streaming results from regular tools."""
#         final_result = None
#         last_yielded_value = None
        
#         try:
#             async for yielded_item in result:
#                 if isinstance(yielded_item, MessageChunk):
#                     await self._stream_chunk(yielded_item)
                    
#                     # Capture explicit results from result chunks
#                     if yielded_item.stage == ChunkStage.RESULT and yielded_item.content is not None:
#                         if hasattr(yielded_item.content, 'result'):
#                             final_result = yielded_item.content.result
#                         elif isinstance(yielded_item.content, dict) and 'result' in yielded_item.content:
#                             final_result = yielded_item.content["result"]
#                         else:
#                             final_result = yielded_item.content
#                 else:
#                     # Wrap non-MessageChunk items in a RESULT chunk and stream them
#                     if isinstance(yielded_item, str):
#                         # For string content, create a text result chunk
#                         result_chunk = MessageChunk.from_context(
#                             context=execution_context,
#                             stage=ChunkStage.RESULT,
#                             state=ChunkState.ACTIVE,
#                             content=yielded_item,
#                             display_config={
#                                 "type": "text",
#                                 "show_in_timeline": True,
#                                 "show_header": True
#                             }
#                         )
#                         await self._stream_chunk(result_chunk)
                    
#                     # Store last yielded value for final result
#                     last_yielded_value = yielded_item
#         except Exception as e:
#             # Tool raised an exception during streaming - handle gracefully but mark as error
#             self.logger.error(f"Tool '{tool_name}' raised exception during streaming: {e}")
            
#             # Stream an error chunk to show the failure visually
#             if self.stream_handler:
#                 error_chunk = MessageChunk.from_context(
#                     context=execution_context,
#                     stage=ChunkStage.RESULT,
#                     state=ChunkState.COMPLETE,
#                     status=ChunkStatus.ERROR,
#                     content={
#                         "error": str(e),
#                         "error_type": type(e).__name__,
#                         "message": f"Tool '{tool_name}' failed during execution"
#                     },
#                     display_config={
#                         "type": "error",
#                         "title": f"{tool_name.title()} Error",
#                         "icon": "x_circle",
#                         "expandable": True,
#                         "start_expanded": True,
#                         "show_header": True
#                     }
#                 )
#                 await self._stream_chunk(error_chunk)
            
#             # Re-raise to be handled by main exception handler for agent communication
#             raise e
        
#         # Use explicit result or fall back to last yielded value
#         if final_result is None and last_yielded_value is not None:
#             final_result = last_yielded_value
            
#         self.logger.info(f"Tool '{tool_name}' completed with result type: {type(final_result)}")
#         return final_result

#     async def _process_sub_agent_result(
#         self,
#         result: AsyncGenerator,
#         tool_instance: 'BaseTool',
#         tool_name: str,
#         llm_tool_call_id: str
#     ) -> Any:
#         """
#         Process sub-agent results - pass through chunks and extract final response.
#         Sub-agents handle their own START/INPUT/RESULT/END streaming.
#         Uses _is_final_response flag for reliable result extraction.
#         """
#         final_response = f"Sub-agent {tool_name} completed successfully"
        
#         try:
#             async for chunk in result:
#                 # Pass through sub-agent chunks as-is for UI streaming
#                 await self._stream_chunk(chunk)
                
#                 # Look for the final response chunk with metadata flag
#                 if (chunk.content and 
#                     isinstance(chunk.content, dict) and 
#                     chunk.content.get("_is_final_response")):
#                     extracted_response = chunk.content.get("final_response")
#                     if extracted_response:
#                         final_response = extracted_response
                        
#         except Exception as e:
#             # Sub-agent raised an exception during streaming - re-raise to be handled by main exception handler
#             self.logger.error(f"Sub-agent '{tool_name}' raised exception during streaming: {e}")
#             # Sub-agents handle their own error display, so just re-raise
#             raise e
        
#         self.logger.info(f"Sub-agent '{tool_name}' completed with final response: {final_response[:100]}{'...' if len(final_response) > 100 else ''}")
#         return final_response

#     async def execute_tools_concurrently(
#         self,
#         tool_calls: List[Dict[str, Any]], # OpenAI format with optional _context
#         conversation_id: str,
#         message_id: str,
#         agent_call_id: str,
#         agent_parent_call_id: str | None, # can we get rid of this?
#         agent_root_call_id: str,
#         invoking_agent_name: str
#     ) -> dict[str, Any]:
#         """Executes multiple tools concurrently and returns their collated results.
        
#         Accepts OpenAI format tool calls with optional _context fields.
#         """
#         if not tool_calls: # seems like we don't need
#             self.logger.warning("No tool calls to execute")
#             return {}
#         tasks = []
#         # Generate a shared batch ID if multiple tools are invoked concurrently
#         batch_id: str | None = f"batch_{uuid.uuid4().hex[:8]}" if len(tool_calls) > 1 else None
        
#         for tool_call in tool_calls:
#             llm_tc_id = tool_call["id"]
#             tool_name = tool_call["function"]["name"]
#             args_str = tool_call["function"]["arguments"]
            
#             task = self.execute_tool(
#                 tool_name=tool_name,
#                 llm_tool_call_id=llm_tc_id,
#                 args_str=args_str,
#                 conversation_id=conversation_id,
#                 message_id=message_id,
#                 agent_call_id=agent_call_id,
#                 agent_root_call_id=agent_root_call_id,
#                 invoking_agent_name=invoking_agent_name
#             )
#             tasks.append(task)
        
#         tool_responses: list[ToolResponse] = await asyncio.gather(*tasks, return_exceptions=True)
        
#         results_for_agent_history: dict[str, Any] = {}
#         for i, response_or_exc in enumerate(tool_responses):
#             # Get the tool call ID from the original tool call
#             llm_tool_call_id_for_response = tool_calls[i]["id"]
#             tool_name_for_response = tool_calls[i]["function"]["name"]
            
#             if isinstance(response_or_exc, ToolResponse):
#                 if response_or_exc.error:
#                     results_for_agent_history[llm_tool_call_id_for_response] = {"error": response_or_exc.error, "error_type": response_or_exc.error.type}
#                     self.logger.warning(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) failed: {response_or_exc.error.message}")
#                 else:
#                     results_for_agent_history[llm_tool_call_id_for_response] = response_or_exc.result
#             elif isinstance(response_or_exc, Exception):
#                 self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) raised an exception during asyncio.gather: {response_or_exc}", exc_info=True)
#                 results_for_agent_history[llm_tool_call_id_for_response] = {"error": str(response_or_exc), "error_type": type(response_or_exc).__name__}
#             else:
#                 self.logger.error(f"Tool '{tool_name_for_response}' (LLM ID: {llm_tool_call_id_for_response}) returned unexpected type from gather: {type(response_or_exc)}")
#                 results_for_agent_history[llm_tool_call_id_for_response] = {"error": "Unexpected return type from tool execution", "error_type": "UnknownExecutionError"}

#         return results_for_agent_history

