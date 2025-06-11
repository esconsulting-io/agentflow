"""
agent-server/framework/conversation/conversation_manager.py

This module serves as the entry point for all agent-based
conversations. It's responsible for managing the lifecycle of a single conversation turn.

Key Features:
1. Conversation Management:
   - Agent selection and initialization
   - Message processing and routing
   - Stream handling setup
   - Error handling and recovery

2. Stream Management:
   - Sets up stream handlers for agents
   - Ensures proper chunk propagation
   - Handles streaming errors gracefully
   - Manages conversation state

3. Error Handling:
   - Agent not found errors
   - Critical execution errors
   - Stream handling errors
   - Error chunk generation

Usage:
    manager = Conversation()
    await manager.process_message(
        agent_name="research_agent",
        message="What is quantum computing?",
        conversation_id="conv_123",
        message_id="msg_123",
        history=[...],
        stream_handler=my_stream_handler
    )

Important Notes:
- Zero middleware design (minimal processing)
- Delegates actual execution to agents
- Handles streaming setup only
- Manages critical error states
- Ensures proper cleanup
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
        self.logger = get_logger()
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
                self.logger.error(f"Agent '{agent_name}' not found in registry.")
                # If stream_handler is available, send an error chunk
                error_call_id = f"err_conv_{uuid.uuid4().hex[:8]}"
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR,
                    role=MessageRole.SYSTEM,
                    error={"message": f"Agent '{agent_name}' not found in registry.", "type": "AgentNotFoundError"},
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_name=agent_name, # Technically agent context not fully established
                    execution_level=ExecutionLevel.MASTER_AGENT, # Or a general error level
                    is_final_chunk=True,
                    call_id=error_call_id,
                    root_call_id=error_call_id,
                    timestamp=datetime.utcnow(),
                    chunk_id=f"chk_{uuid.uuid4().hex[:8]}"
                )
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
                call_id = f"err_conv_crit_{uuid.uuid4().hex[:8]}"
                error_chunk = StreamChunk(
                    type=ChunkType.ERROR,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_name=agent_name if 'agent' in locals() and agent else "unknown_agent",
                    execution_level=ExecutionLevel.MASTER_AGENT,
                    call_id=call_id,
                    root_call_id=call_id,
                    role=MessageRole.SYSTEM,
                    error={"message": f"A critical error occurred: {str(e)}", "type": type(e).__name__},
                    is_final_chunk=True,
                    timestamp=datetime.utcnow(),
                    chunk_id=f"chk_crit_{uuid.uuid4().hex[:8]}"
                )
                await stream_handler(error_chunk)
            except Exception as e_stream_final:
                self.logger.error(
                    f"ConversationManager: Failed to send final critical error chunk to client: {e_stream_final}"
                )
            # Depending on policy, might re-raise, but for a manager, logging might be sufficient.