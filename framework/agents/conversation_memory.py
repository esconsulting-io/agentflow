"""
Conversation Memory Management

This module provides sophisticated conversation history management for agents,
including smart pruning, context preservation, and configurable limits.
"""

from typing import List, Dict, Any, Optional, Tuple
from dataclasses import dataclass
from ..models.enums import MessageRole


@dataclass
class MemoryConfig:
    """Configuration for conversation memory management."""
    max_total_messages: int = 50  # Maximum total messages before pruning
    target_messages: int = 30     # Target number of messages after pruning
    preserve_recent_turns: int = 10  # Always preserve this many recent complete turns
    preserve_system_messages: bool = True  # Always preserve system messages
    preserve_tool_call_context: bool = True  # Keep tool calls with their results together
    max_consecutive_tool_calls: int = 5  # Limit consecutive tool calls to prevent bloat


class ConversationMemoryManager:
    """
    Sophisticated conversation memory management with smart pruning.
    
    This class manages conversation history to prevent memory bloat while
    preserving important context and maintaining conversation coherence.
    """
    
    def __init__(self, config: Optional[MemoryConfig] = None):
        self.config = config or MemoryConfig()
    
    def manage_conversation_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Manage conversation history with smart pruning if needed.
        
        Args:
            history: Current conversation history
            
        Returns:
            Managed conversation history
        """
        if len(history) <= self.config.max_total_messages:
            return history
        
        # Need to prune - use smart pruning strategy
        return self._smart_prune_history(history)
    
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