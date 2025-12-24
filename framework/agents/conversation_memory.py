"""
Conversation Memory Management

Manages conversation history to optimize LLM context while preserving full history in database.

Key Principle:
- Database stores FULL conversation (never pruned)
- UI shows FULL conversation (loads from database)
- LLM receives PRUNED conversation (system + optional summary + recent N messages)
"""

import json
from dataclasses import dataclass
from typing import Any

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole
from framework.utils.sse import safe_json_serialize

logger = get_logger()


@dataclass
class MemoryConfig:
    """Configuration for conversation memory management."""
    
    # When to start pruning
    max_total_messages: int = 50
    
    # How many recent messages to keep after pruning
    target_messages: int = 10
    
    # Preserve recent complete turns (user + assistant pairs)
    preserve_recent_turns: int = 5
    
    # Summarization settings
    enable_summarization: bool = True
    summary_max_tokens: int = 10_000


class ConversationMemoryManager:
    """
    Simple conversation memory manager for LLM context optimization.
    
    Strategy:
    1. If conversation under limit: send all messages to LLM
    2. If conversation over limit:
       - Keep: System messages (always)
       - Keep: Last N messages (recent context)
       - Optional: Summarize old messages into one user message
    
    The pruned conversation is ONLY used for LLM calls - full history
    remains in database for UI display.
    """
    
    def __init__(
        self,
        config: MemoryConfig | None = None,
        llm_service = None,
    ):
        """
        Initialize conversation memory manager.
        
        Args:
            config: Memory configuration
            llm_service: LLM service for summarization (optional)
        """
        self.config = config or MemoryConfig()
        self.llm_service = llm_service
    
    async def manage_conversation_history(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Manage conversation history for LLM context.
        
        This method prepares conversation history for LLM calls by:
        - Keeping system messages
        - Keeping recent N messages
        - Optionally summarizing older messages
        
        Note: This does NOT modify the database - pruning is only for LLM efficiency.
        
        Args:
            history: Full conversation history
            
        Returns:
            Pruned history optimized for LLM context
        """
        if not history:
            return history
        
        # Under limit - send everything
        if len(history) <= self.config.max_total_messages:
            return history
        
        # Separate system messages (always keep)
        system_msgs = [m for m in history if m.get("role") == "system"]
        conversation_msgs = [m for m in history if m.get("role") != "system"]
        
        # Calculate how many recent messages to keep
        num_recent = self._calculate_recent_count(conversation_msgs)
        
        # Split into old and recent
        recent_msgs = conversation_msgs[-num_recent:] if num_recent > 0 else []
        old_msgs = conversation_msgs[:-num_recent] if num_recent < len(conversation_msgs) else []
        
        # No old messages - just return system + recent
        if not old_msgs:
            return system_msgs + recent_msgs
        
        # Handle old messages
        if self.config.enable_summarization and self.llm_service:
            try:
                summary_text = await self._summarize_messages(old_msgs)
                summary_msg = {
                    # Summary should not be treated as user instruction.
                    "role": "system",
                    "content": f"<conversation_summary>\n{summary_text}\n</conversation_summary>",
                }
                logger.info(f"Summarized {len(old_msgs)} old messages")
                return system_msgs + [summary_msg] + recent_msgs
            except Exception as e:
                logger.warning(f"Failed to summarize conversation: {e}")
                # Fallback: just drop old messages
                return system_msgs + recent_msgs
        else:
            # No summarization - just drop old messages
            return system_msgs + recent_msgs
    
    def _calculate_recent_count(self, messages: list[dict[str, Any]]) -> int:
        """
        Calculate how many recent messages to preserve.
        
        Preserves complete turns (user + assistant pairs) based on preserve_recent_turns config.
        
        Args:
            messages: Conversation messages (excluding system)
            
        Returns:
            Number of messages to keep
        """
        if not messages:
            return 0
        
        # Count backwards to find N complete turns
        turn_count = 0
        msg_count = 0
        
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            role = msg.get("role")
            
            # Count user messages as turn markers
            if role == "user":
                turn_count += 1
                if turn_count > self.config.preserve_recent_turns:
                    break
            
            msg_count += 1
        
        # Ensure we keep at least target_messages
        return max(msg_count, self.config.target_messages)
    
    async def _summarize_messages(self, messages: list[dict[str, Any]]) -> str:
        """
        Summarize messages using LLM.
        
        Args:
            messages: Messages to summarize
            
        Returns:
            Summary text
        """
        # Format messages as readable text
        formatted = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            
            # Skip empty messages
            if not content:
                continue
            
            # Format based on role
            if role == "user":
                formatted.append(f"User: {content}")
            elif role == "assistant":
                formatted.append(f"Assistant: {content}")
            elif role == "tool":
                # Simplify tool results
                try:
                    # Avoid assuming tool content is a string.
                    safe_content = safe_json_serialize(content)
                    preview = (
                        safe_content
                        if isinstance(safe_content, str)
                        else json.dumps(safe_content)
                    )
                except Exception:
                    preview = str(content)
                formatted.append(f"Tool result: {preview[:200]}...")
        
        conversation_text = "\n".join(formatted)
        # Hard bound: prevent runaway prompt sizes.
        # (We keep the most recent portion, which is usually most useful for summarization.)
        max_chars = 20_000
        if len(conversation_text) > max_chars:
            conversation_text = conversation_text[-max_chars:]
        
        # Call LLM to summarize
        prompt = f"""Summarize this conversation in a few paragraphs, focusing on key topics and decisions:

{conversation_text}

Summary:"""
        
        # Use a small, fast model for summarization
        response = await self.llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=DEFAULT_AGENT_LLM_MODEL,
            temperature=0.0,
            stream=False,
            max_tokens=self.config.summary_max_tokens,
        )
        
        # Extract summary from response
        if hasattr(response, 'choices') and response.choices:
            return response.choices[0].message.content.strip()
        else:
            raise ValueError("Invalid LLM response format")
