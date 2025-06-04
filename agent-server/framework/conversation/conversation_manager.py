"""
agent-server/framework/conversation/conversation_manager.py

This module contains the Conversation class, which serves as the central coordinator
for agent-based conversations.
"""

import uuid
# from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Awaitable

from ..enhanced_logger import get_logger
from ..models import (
    ChunkType, MessageRole, StreamChunk, ExecutionLevel
)
from ..registry import agent_registry
from ..base_agent import BaseAgent

logger = get_logger()

class Conversation:
    """
    Manages the execution of an agent's run cycle in response to a user message.
    This class is a thin layer responsible for:
    1. Retrieving the appropriate agent.
    2. Setting up the agent with a stream_handler that directs output to the client.
    3. Invoking the agent's main run method.
    4. Ensuring the agent's execution flow completes.
    """
    
    def __init__(self):
        """
        Initialize the Conversation manager.
        """
        self.logger = logger
        self.logger.debug("Conversation manager initialized (Zero Middleware).")

    async def process_message(
        self,
        agent_name: str,
        message: str,
        conversation_id: str,
        message_id: str,
        history: List[Dict[str, Any]],
        stream_handler: Callable[[StreamChunk], Awaitable[None]],
    ) -> None:
        """
        Processes a user message by invoking the specified agent.

        Args:
            agent_name: The name of the master agent to use.
            message: The user's message.
            conversation_id: Unique ID for the conversation.
            message_id: Unique ID for this message.
            history: Conversation history.
            stream_handler: An async callable that takes a StreamChunk and sends it to the client.
        """
        self.logger.info(
            f"Processing message for agent '{agent_name}'. ConvID: {conversation_id}, MsgID: {message_id}"
        )

        try:
            agent: Optional[BaseAgent] = agent_registry.get(agent_name)
            if not agent:
                err_msg = f"Agent '{agent_name}' not found in registry."
                self.logger.error(err_msg)
                # If stream_handler is available, send an error chunk
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR,
                    role=MessageRole.SYSTEM,
                    error={"message": err_msg, "type": "AgentNotFoundError"},
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_name=agent_name, # Technically agent context not fully established
                    execution_level=ExecutionLevel.MASTER_AGENT, # Or a general error level
                    is_final_chunk=True
                )
                # Fill other required fields for StreamChunk if necessary by stream_handler's expectations
                # (e.g. call_id, root_call_id might be generated here or expected to be None)
                error_chunk.call_id = f"err_conv_{uuid.uuid4().hex[:8]}"
                error_chunk.root_call_id = error_chunk.call_id 
                error_chunk.timestamp = datetime.utcnow()
                error_chunk.chunk_id = f"chk_{uuid.uuid4().hex[:8]}"

                await stream_handler(error_chunk)
                return
            
            # Ensure agent is initialized (loads its config, tools etc.)
            # BaseAgent._ensure_initialized() is called at the start of agent.run()
            
            agent.set_stream_handler(stream_handler)
            
            self.logger.debug(f"Invoking agent.run() for '{agent_name}'")
            
            # The agent's run method is an async generator.
            # We iterate through it to drive its execution.
            # The stream_handler (set above) is responsible for actually sending chunks.
            async for _chunk in agent.run(
                message=message,
                conversation_id=conversation_id,
                message_id=message_id,
                history=history,
                stream=True, # Explicitly tell agent to stream (though it's implied by setting handler)
                parent_call_id=None # Master agent has no parent_call_id for its run
            ):
                # The stream_handler processed the chunk. Logging here can be verbose.
                # self.logger.debug(f"Chunk processed by agent '{agent_name}': {_chunk.type}")
                pass
            
            self.logger.info(f"Agent '{agent_name}' run completed for ConvID: {conversation_id}, MsgID: {message_id}")

        except Exception as e:
            self.logger.error(
                f"ConversationManager: Critical error during processing for agent '{agent_name}': {e}",
                exc_info=True
            )
            # Attempt to send a final error chunk to the client if possible
            try:
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR,
                    role=MessageRole.SYSTEM,
                    error={"message": f"A critical error occurred: {str(e)}", "type": type(e).__name__},
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_name=agent_name if 'agent' in locals() and agent else "unknown_agent",
                    execution_level=ExecutionLevel.MASTER_AGENT, # Or specific error level
                    is_final_chunk=True
                )
                error_chunk.call_id = f"err_conv_crit_{uuid.uuid4().hex[:8]}"
                error_chunk.root_call_id = error_chunk.call_id
                error_chunk.timestamp = datetime.utcnow()
                error_chunk.chunk_id = f"chk_crit_{uuid.uuid4().hex[:8]}"
                await stream_handler(error_chunk)
            except Exception as e_stream_final:
                self.logger.error(
                    f"ConversationManager: Failed to send final critical error chunk to client: {e_stream_final}"
                )
            # Depending on policy, might re-raise, but for a manager, logging might be sufficient.