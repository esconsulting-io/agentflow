"""
Conversation Memory Management

This module provides sophisticated conversation history management for agents,
including smart pruning, context preservation, summarization, and configurable limits.
"""

from typing import List, Dict, Any, Optional, Tuple, Union
from dataclasses import dataclass
from abc import ABC, abstractmethod
import asyncio
from ..models.enums import MessageRole


@dataclass
class MemoryConfig:
    """Enhanced configuration for conversation memory management."""
    # Token-based limits (more precise than message count)
    max_token_limit: int = 4000  # Maximum tokens before pruning
    target_tokens: int = 2500    # Target tokens after pruning
    
    # Message-based limits (fallback when no LLM available)
    max_total_messages: int = 50  # Maximum total messages before pruning
    target_messages: int = 30     # Target number of messages after pruning
    
    # Context preservation settings
    preserve_recent_turns: int = 5  # Always preserve this many recent complete turns
    preserve_system_messages: bool = True  # Always preserve system messages
    preserve_tool_call_context: bool = True  # Keep tool calls with their results together
    max_consecutive_tool_calls: int = 5  # Limit consecutive tool calls to prevent bloat
    
    # Summarization settings
    enable_summarization: bool = True  # Enable LLM-based summarization
    summary_max_tokens: int = 500  # Maximum tokens for summary content
    human_prefix: str = "Human"  # Prefix for human messages in summaries
    ai_prefix: str = "AI"  # Prefix for AI messages in summaries


class TokenCounter(ABC):
    """Abstract interface for token counting."""
    
    @abstractmethod
    def count_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """Count tokens in a list of messages."""
        pass
    
    @abstractmethod
    async def acount_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """Async version of token counting."""
        pass


class SimpleTokenCounter(TokenCounter):
    """Simple token counter that estimates tokens based on character count."""
    
    def __init__(self, chars_per_token: float = 4.0):
        """Initialize with average characters per token (default: 4 for English)."""
        self.chars_per_token = chars_per_token
    
    def count_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """Count tokens by estimating from character count."""
        total_chars = 0
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total_chars += len(content)
            # Add some overhead for message structure
            total_chars += 20  # Rough estimate for role, formatting, etc.
        
        return int(total_chars / self.chars_per_token)
    
    async def acount_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """Async version - just calls sync version since it's fast."""
        return self.count_tokens(messages)


class SummarizerMixin:
    """Mixin for LLM-based conversation summarization (inspired by LangChain)."""
    
    def __init__(self, llm_service=None, config: Optional[MemoryConfig] = None):
        self.llm_service = llm_service
        self.config = config or MemoryConfig()
        self.summary_buffer = ""  # Moving summary of older conversations
    
    def _normalize_role(self, role: Any) -> MessageRole:
        """Normalize role to MessageRole enum."""
        if isinstance(role, MessageRole):
            return role
        elif isinstance(role, str):
            try:
                return MessageRole(role.lower())
            except ValueError:
                # Handle legacy role names
                role_mapping = {
                    "user": MessageRole.USER,
                    "assistant": MessageRole.ASSISTANT,
                    "system": MessageRole.SYSTEM,
                    "tool": MessageRole.TOOL,
                    "function": MessageRole.TOOL  # Legacy
                }
                return role_mapping.get(role.lower(), MessageRole.USER)
        else:
            return MessageRole.USER
    
    def _get_buffer_string(self, messages: List[Dict[str, Any]]) -> str:
        """Convert messages to string format for summarization."""
        lines = []
        for msg in messages:
            role = self._normalize_role(msg.get("role"))
            content = msg.get("content", "")
            
            if role == MessageRole.USER:
                lines.append(f"{self.config.human_prefix}: {content}")
            elif role == MessageRole.ASSISTANT:
                lines.append(f"{self.config.ai_prefix}: {content}")
            elif role == MessageRole.SYSTEM:
                lines.append(f"System: {content}")
            elif role == MessageRole.TOOL:
                lines.append(f"Tool: {content}")
        
        return "\n".join(lines)
    
    def _get_summary_prompt(self, existing_summary: str, new_lines: str) -> str:
        """Generate the summarization prompt (based on LangChain's approach)."""
        return f"""Progressively summarize the lines of conversation provided, adding onto the previous summary returning a new summary.

EXAMPLE
Current summary:
The human asks what the AI thinks of artificial intelligence. The AI thinks artificial intelligence is a force for good.

New lines of conversation:
Human: Why do you think artificial intelligence is a force for good?
AI: Because artificial intelligence will help humans reach their full potential.

New summary:
The human asks what the AI thinks of artificial intelligence. The AI thinks artificial intelligence is a force for good because it will help humans reach their full potential.
END OF EXAMPLE

Current summary:
{existing_summary}

New lines of conversation:
{new_lines}

New summary:"""
    
    def predict_new_summary(self, messages: List[Dict[str, Any]], existing_summary: str) -> str:
        """Generate a new summary from messages and existing summary."""
        if not self.llm_service:
            return existing_summary
        
        new_lines = self._get_buffer_string(messages)
        if not new_lines.strip():
            return existing_summary
        
        prompt = self._get_summary_prompt(existing_summary, new_lines)
        
        try:
            # Use the LLM service to generate summary
            response = self.llm_service.generate_response(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=self.config.summary_max_tokens
            )
            return response.get("content", existing_summary)
        except Exception:
            # Fallback to existing summary if LLM fails
            return existing_summary
    
    async def apredict_new_summary(self, messages: List[Dict[str, Any]], existing_summary: str) -> str:
        """Async version of summary prediction."""
        if not self.llm_service:
            return existing_summary
        
        new_lines = self._get_buffer_string(messages)
        if not new_lines.strip():
            return existing_summary
        
        prompt = self._get_summary_prompt(existing_summary, new_lines)
        
        try:
            # Use async LLM service if available
            if hasattr(self.llm_service, 'agenerate_response'):
                response = await self.llm_service.agenerate_response(
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=self.config.summary_max_tokens
                )
                return response.get("content", existing_summary)
            else:
                # Fallback to sync version
                return await asyncio.get_event_loop().run_in_executor(
                    None, self.predict_new_summary, messages, existing_summary
                )
        except Exception:
            # Fallback to existing summary if LLM fails
            return existing_summary


class ConversationMemoryManager(SummarizerMixin):
    """
    Enhanced conversation memory management with smart pruning and summarization.
    
    This class manages conversation history to prevent memory bloat while
    preserving important context, maintaining conversation coherence, and
    optionally summarizing older conversations.
    """
    
    def __init__(self, config: Optional[MemoryConfig] = None, llm_service=None, token_counter: Optional[TokenCounter] = None):
        self.config = config or MemoryConfig()
        self.token_counter = token_counter
        super().__init__(llm_service, self.config)
    
    def manage_conversation_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Manage conversation history with smart pruning if needed.
        
        Args:
            history: Current conversation history
            
        Returns:
            Managed conversation history
        """
        # Try token-based management first
        if self.token_counter:
            try:
                token_count = self.token_counter.count_tokens(history)
                if token_count <= self.config.max_token_limit:
                    return history
                
                if self.config.enable_summarization and self.llm_service:
                    return self._smart_prune_with_summary(history)
                else:
                    return self._smart_prune_token_based(history)
            except Exception:
                # Fallback to message-based management
                pass
        
        # Fallback to message-based management
        if len(history) <= self.config.max_total_messages:
            return history
        
        return self._smart_prune_history(history)
    
    async def amanage_conversation_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Async version of conversation history management.
        
        Args:
            history: Current conversation history
            
        Returns:
            Managed conversation history
        """
        # Try token-based management first
        if self.token_counter:
            try:
                token_count = await self.token_counter.acount_tokens(history)
                if token_count <= self.config.max_token_limit:
                    return history
                
                if self.config.enable_summarization and self.llm_service:
                    return await self._asmart_prune_with_summary(history)
                else:
                    return await self._asmart_prune_token_based(history)
            except Exception:
                # Fallback to message-based management
                pass
        
        # Fallback to message-based management
        if len(history) <= self.config.max_total_messages:
            return history
        
        return self._smart_prune_history(history)
    
    def _smart_prune_with_summary(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Smart pruning with summarization (hybrid approach inspired by LangChain).
        
        Strategy:
        1. Preserve system messages and recent turns
        2. Summarize older messages that exceed token limit
        3. Keep summary + recent messages within token budget
        """
        if not history:
            return history
        
        # Separate system messages and regular conversation
        system_messages = []
        conversation_messages = []
        
        for msg in history:
            role = self._normalize_role(msg.get("role"))
            if role == MessageRole.SYSTEM and self.config.preserve_system_messages:
                system_messages.append(msg)
            else:
                conversation_messages.append(msg)
        
        # Find recent messages to preserve
        recent_messages = self._get_recent_messages(conversation_messages)
        older_messages = conversation_messages[:-len(recent_messages)] if recent_messages else conversation_messages
        
        # Calculate tokens for recent messages + system messages
        if self.token_counter:
            recent_tokens = self.token_counter.count_tokens(system_messages + recent_messages)
            
            # If recent messages alone exceed limit, use aggressive pruning
            if recent_tokens >= self.config.max_token_limit:
                return self._smart_prune_token_based(history)
        
        # Summarize older messages if they exist
        if older_messages:
            # Update summary with older messages
            self.summary_buffer = self.predict_new_summary(older_messages, self.summary_buffer)
            
            # Create summary message
            if self.summary_buffer:
                summary_msg = {
                    "role": "system",
                    "content": f"Summary of previous conversation:\n{self.summary_buffer}"
                }
                return system_messages + [summary_msg] + recent_messages
        
        return system_messages + recent_messages
    
    async def _asmart_prune_with_summary(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Async version of smart pruning with summary."""
        if not history:
            return history
        
        # Separate system messages and regular conversation
        system_messages = []
        conversation_messages = []
        
        for msg in history:
            role = self._normalize_role(msg.get("role"))
            if role == MessageRole.SYSTEM and self.config.preserve_system_messages:
                system_messages.append(msg)
            else:
                conversation_messages.append(msg)
        
        # Find recent messages to preserve
        recent_messages = self._get_recent_messages(conversation_messages)
        older_messages = conversation_messages[:-len(recent_messages)] if recent_messages else conversation_messages
        
        # Calculate tokens for recent messages + system messages
        if self.token_counter:
            recent_tokens = await self.token_counter.acount_tokens(system_messages + recent_messages)
            
            # If recent messages alone exceed limit, use aggressive pruning
            if recent_tokens >= self.config.max_token_limit:
                return await self._asmart_prune_token_based(history)
        
        # Summarize older messages if they exist
        if older_messages:
            # Update summary with older messages
            self.summary_buffer = await self.apredict_new_summary(older_messages, self.summary_buffer)
            
            # Create summary message
            if self.summary_buffer:
                summary_msg = {
                    "role": "system",
                    "content": f"Summary of previous conversation:\n{self.summary_buffer}"
                }
                return system_messages + [summary_msg] + recent_messages
        
        return system_messages + recent_messages
    
    def _smart_prune_token_based(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Token-based pruning without summarization."""
        if not self.token_counter:
            return self._smart_prune_history(history)
        
        # Use similar logic to LangChain's approach
        current_tokens = self.token_counter.count_tokens(history)
        
        if current_tokens <= self.config.target_tokens:
            return history
        
        # Preserve recent messages and remove older ones
        result = history[:]
        
        while len(result) > 1 and self.token_counter.count_tokens(result) > self.config.target_tokens:
            # Remove oldest non-system message
            removed = False
            for i, msg in enumerate(result):
                role = self._normalize_role(msg.get("role"))
                if role != MessageRole.SYSTEM:
                    result.pop(i)
                    removed = True
                    break
            
            if not removed:
                break
        
        return result
    
    async def _asmart_prune_token_based(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Async token-based pruning without summarization."""
        if not self.token_counter:
            return self._smart_prune_history(history)
        
        # Use similar logic to LangChain's approach
        current_tokens = await self.token_counter.acount_tokens(history)
        
        if current_tokens <= self.config.target_tokens:
            return history
        
        # Preserve recent messages and remove older ones
        result = history[:]
        
        while len(result) > 1:
            current_tokens = await self.token_counter.acount_tokens(result)
            if current_tokens <= self.config.target_tokens:
                break
            
            # Remove oldest non-system message
            removed = False
            for i, msg in enumerate(result):
                role = self._normalize_role(msg.get("role"))
                if role != MessageRole.SYSTEM:
                    result.pop(i)
                    removed = True
                    break
            
            if not removed:
                break
        
        return result
    
    def _get_recent_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Get recent complete conversation turns."""
        if not messages:
            return []
        
        # Find recent complete turns (user -> assistant pairs)
        recent_turn_count = 0
        recent_start_idx = len(messages)
        
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.USER:
                recent_turn_count += 1
                if recent_turn_count <= self.config.preserve_recent_turns:
                    recent_start_idx = i
                else:
                    break
        
        return messages[recent_start_idx:]
    
    def clear_summary(self):
        """Clear the summary buffer."""
        self.summary_buffer = ""
    
    def get_summary(self) -> str:
        """Get the current summary buffer."""
        return self.summary_buffer
    
    def _smart_prune_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Smart pruning that preserves important context.
        
        Strategy:
        1. Always preserve system messages (if configured)
        2. Always preserve recent complete conversation turns
        3. Preserve tool call/result pairs together
        4. Remove oldest non-essential messages first
        5. Prevent excessive consecutive tool calls
        """
        if not history:
            return history
        
        # Separate messages by type and importance
        system_messages = []
        recent_messages = []
        older_messages = []
        
        # Find recent complete turns (user -> assistant pairs)
        recent_turn_count = 0
        recent_start_idx = len(history)
        
        for i in range(len(history) - 1, -1, -1):
            msg = history[i]
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.USER:
                recent_turn_count += 1
                if recent_turn_count <= self.config.preserve_recent_turns:
                    recent_start_idx = i
                else:
                    break
        
        # Categorize messages
        for i, msg in enumerate(history):
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.SYSTEM and self.config.preserve_system_messages:
                system_messages.append(msg)
            elif i >= recent_start_idx:
                recent_messages.append(msg)
            else:
                older_messages.append(msg)
        
        # If we still have too many messages, we need to be more aggressive
        current_total = len(system_messages) + len(recent_messages) + len(older_messages)
        
        if current_total > self.config.target_messages:
            # Remove older messages more aggressively
            messages_to_remove = current_total - self.config.target_messages
            
            # First, remove excessive tool calls from older messages
            older_messages = self._reduce_tool_call_bloat(older_messages)
            
            # If still too many, remove oldest non-system messages
            if len(older_messages) > messages_to_remove:
                # Keep tool call/result pairs together when removing
                older_messages = self._remove_oldest_preserving_context(
                    older_messages, 
                    len(older_messages) - messages_to_remove
                )
            else:
                # Need to remove from recent messages too
                remaining_to_remove = messages_to_remove - len(older_messages)
                older_messages = []
                
                if remaining_to_remove > 0 and len(recent_messages) > remaining_to_remove:
                    recent_messages = self._remove_oldest_preserving_context(
                        recent_messages,
                        len(recent_messages) - remaining_to_remove
                    )
        
        # Reassemble the conversation
        managed_history = system_messages + older_messages + recent_messages
        
        # Final validation - ensure we don't have orphaned tool results
        managed_history = self._ensure_tool_call_consistency(managed_history)
        
        return managed_history
    
    def _normalize_role(self, role: Any) -> MessageRole:
        """Normalize role to MessageRole enum."""
        if isinstance(role, MessageRole):
            return role
        elif isinstance(role, str):
            try:
                return MessageRole(role.lower())
            except ValueError:
                # Handle legacy role names
                role_mapping = {
                    "user": MessageRole.USER,
                    "assistant": MessageRole.ASSISTANT,
                    "system": MessageRole.SYSTEM,
                    "tool": MessageRole.TOOL,
                    "function": MessageRole.TOOL  # Legacy
                }
                return role_mapping.get(role.lower(), MessageRole.USER)
        else:
            return MessageRole.USER
    
    def _reduce_tool_call_bloat(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Reduce excessive consecutive tool calls to prevent memory bloat.
        """
        if not messages:
            return messages
        
        result = []
        consecutive_tool_count = 0
        
        for msg in messages:
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.TOOL:
                consecutive_tool_count += 1
                
                # Only keep if within limit
                if consecutive_tool_count <= self.config.max_consecutive_tool_calls:
                    result.append(msg)
                # else: skip this tool message
            else:
                # Reset counter on non-tool message
                consecutive_tool_count = 0
                result.append(msg)
        
        return result
    
    def _remove_oldest_preserving_context(
        self, 
        messages: List[Dict[str, Any]], 
        target_count: int
    ) -> List[Dict[str, Any]]:
        """
        Remove oldest messages while preserving tool call/result context.
        """
        if len(messages) <= target_count:
            return messages
        
        # Identify tool call/result pairs that should stay together
        tool_call_pairs = self._identify_tool_call_pairs(messages)
        
        # Start from the end and work backwards to preserve context
        result = messages[:]
        messages_to_remove = len(messages) - target_count
        
        i = 0
        while i < len(result) and messages_to_remove > 0:
            # Check if this message is part of a tool call pair
            is_part_of_pair = any(
                i >= pair_start and i <= pair_end 
                for pair_start, pair_end in tool_call_pairs
            )
            
            if not is_part_of_pair:
                # Safe to remove
                result.pop(i)
                messages_to_remove -= 1
            else:
                # Skip messages that are part of tool call pairs
                i += 1
        
        # If we still need to remove more and only have paired messages left,
        # remove entire pairs starting from the oldest
        if messages_to_remove > 0:
            for pair_start, pair_end in tool_call_pairs:
                if messages_to_remove <= 0:
                    break
                
                # Remove entire pair
                pair_length = pair_end - pair_start + 1
                if pair_start < len(result):
                    # Adjust for already removed messages
                    adjusted_start = max(0, pair_start)
                    adjusted_end = min(len(result), adjusted_start + pair_length)
                    
                    for _ in range(adjusted_end - adjusted_start):
                        if adjusted_start < len(result) and messages_to_remove > 0:
                            result.pop(adjusted_start)
                            messages_to_remove -= 1
        
        return result
    
    def _identify_tool_call_pairs(self, messages: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
        """
        Identify tool call/result pairs that should be kept together.
        
        Returns list of (start_index, end_index) tuples for each pair.
        """
        pairs = []
        
        for i, msg in enumerate(messages):
            role = self._normalize_role(msg.get("role"))
            
            # Look for assistant messages with tool calls
            if (role == MessageRole.ASSISTANT and 
                msg.get("tool_calls")):
                
                # Find corresponding tool results
                tool_call_ids = {tc.get("id") for tc in msg.get("tool_calls", [])}
                pair_start = i
                pair_end = i
                
                # Look forward for tool results
                for j in range(i + 1, len(messages)):
                    next_msg = messages[j]
                    next_role = self._normalize_role(next_msg.get("role"))
                    
                    if (next_role == MessageRole.TOOL and 
                        next_msg.get("tool_call_id") in tool_call_ids):
                        pair_end = j
                    elif next_role in [MessageRole.USER, MessageRole.ASSISTANT]:
                        # Stop looking when we hit the next conversation turn
                        break
                
                if pair_end > pair_start:
                    pairs.append((pair_start, pair_end))
        
        return pairs
    
    def _ensure_tool_call_consistency(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Ensure no orphaned tool calls or tool results remain.
        """
        result = []
        tool_call_ids = set()
        
        # First pass: collect all tool call IDs and remove orphaned tool results
        for msg in messages:
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.ASSISTANT and msg.get("tool_calls"):
                # Collect tool call IDs
                for tc in msg.get("tool_calls", []):
                    if tc.get("id"):
                        tool_call_ids.add(tc.get("id"))
                result.append(msg)
            elif role == MessageRole.TOOL:
                # Only keep tool results that have corresponding tool calls
                tool_call_id = msg.get("tool_call_id")
                if tool_call_id in tool_call_ids:
                    result.append(msg)
                # else: orphaned tool result, skip it
            else:
                result.append(msg)
        
        # Second pass: remove assistant messages with tool calls that have no results
        # (This is less critical but helps with consistency)
        final_result = []
        tool_result_ids = {
            msg.get("tool_call_id") 
            for msg in result 
            if self._normalize_role(msg.get("role")) == MessageRole.TOOL
        }
        
        for msg in result:
            role = self._normalize_role(msg.get("role"))
            
            if role == MessageRole.ASSISTANT and msg.get("tool_calls"):
                # Check if any tool calls have results
                has_results = any(
                    tc.get("id") in tool_result_ids 
                    for tc in msg.get("tool_calls", [])
                )
                
                if has_results:
                    final_result.append(msg)
                else:
                    # Convert to regular assistant message without tool calls
                    cleaned_msg = msg.copy()
                    cleaned_msg.pop("tool_calls", None)
                    final_result.append(cleaned_msg)
            else:
                final_result.append(msg)
        
        return final_result
    
    def get_memory_stats(self, history: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Get statistics about conversation memory usage."""
        role_counts = {}
        for msg in history:
            role = self._normalize_role(msg.get("role"))
            role_counts[role.value] = role_counts.get(role.value, 0) + 1
        
        # Count tool call pairs
        tool_call_pairs = self._identify_tool_call_pairs(history)
        
        return {
            "total_messages": len(history),
            "role_counts": role_counts,
            "tool_call_pairs": len(tool_call_pairs),
            "memory_pressure": len(history) / self.config.max_total_messages,
            "needs_pruning": len(history) > self.config.max_total_messages
        } 