"""
Context builder for assembling LLM messages with artifact state injection.

This module builds the message list for the LLM, dynamically injecting
<system_context> tags to inform the agent about user interactions with
artifacts (e.g., sending an email, confirming a meeting).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService

logger = get_logger()


@dataclass
class ArtifactAction:
    """Represents a user action on an artifact."""
    artifact_id: str
    artifact_type: str
    action: str
    timestamp: datetime


async def build_messages_for_llm(
    conversation_id: str,
    new_user_message: str,
) -> list[dict[str, Any]]:
    """Build message list for LLM, injecting <system_context> tags
    where artifact actions occurred between messages.
    
    Args:
        conversation_id: The conversation ID
        new_user_message: The new user message to append
    
    Returns:
        List of messages formatted for LLM API (role, content dicts)
    """
    # 1. Load all messages ordered by timestamp
    messages = await ConversationService.get_conversation_messages(conversation_id)
    
    # 2. Load all artifacts with their states
    artifacts_data = await ArtifactService.get_artifacts_for_context(conversation_id)
    
    # 3. Build action timeline from artifact states
    actions = extract_artifact_actions(artifacts_data)
    
    # 4. Build result messages with <system_context> injections
    result: list[dict[str, Any]] = []
    prev_assistant_time: datetime | None = None
    
    for msg in messages:
        if msg.role.value == "assistant":
            prev_assistant_time = msg.timestamp
            result.append({
                "role": "assistant",
                "content": msg.content,
            })
        elif msg.role.value == "user":
            # Find actions between prev_assistant_time and this message
            content = msg.content
            if prev_assistant_time:
                relevant_actions = [
                    a for a in actions
                    if prev_assistant_time < a.timestamp < msg.timestamp
                ]
                if relevant_actions:
                    context_block = format_system_context(relevant_actions)
                    content = f"{context_block}\n\n{content}"
            
            result.append({
                "role": "user",
                "content": content,
            })
        elif msg.role.value == "system":
            result.append({
                "role": "system",
                "content": msg.content,
            })
        elif msg.role.value == "tool":
            # Note: Tool messages are typically not persisted to DB (results go to tool_calls table)
            # This handles any legacy data or future changes
            tool_msg = {
                "role": "tool",
                "content": msg.content,
            }
            # tool_call_id may exist on in-memory dict messages but not on MessageData from DB
            if hasattr(msg, "tool_call_id") and msg.tool_call_id:
                tool_msg["tool_call_id"] = msg.tool_call_id
            result.append(tool_msg)
    
    # 5. Handle new user message (check for actions since last assistant)
    now = datetime.now(timezone.utc)
    if messages:
        # Find the last assistant message timestamp
        last_assistant_time = None
        for msg in reversed(messages):
            if msg.role.value == "assistant":
                last_assistant_time = msg.timestamp
                break
        
        if last_assistant_time:
            recent_actions = [
                a for a in actions
                if a.timestamp > last_assistant_time
            ]
            
            if recent_actions:
                context_block = format_system_context(recent_actions)
                new_user_message = f"{context_block}\n\n{new_user_message}"
    
    result.append({
        "role": "user",
        "content": new_user_message,
    })
    
    return result


def extract_artifact_actions(artifacts_data: list[dict[str, Any]]) -> list[ArtifactAction]:
    """Extract action timeline from artifact data.
    
    Actions are derived from state fields ending in "_at" which represent
    timestamps of when actions occurred.
    
    Args:
        artifacts_data: List of artifact data from get_artifacts_for_context
    
    Returns:
        List of ArtifactAction sorted by timestamp
    """
    actions: list[ArtifactAction] = []
    
    for artifact in artifacts_data:
        for action_info in artifact.get("actions", []):
            timestamp_str = action_info.get("timestamp")
            if not timestamp_str:
                continue
            
            # Parse timestamp (handle ISO format)
            try:
                if isinstance(timestamp_str, datetime):
                    timestamp = timestamp_str
                elif isinstance(timestamp_str, str):
                    # Handle various ISO formats
                    timestamp_str = timestamp_str.replace("Z", "+00:00")
                    timestamp = datetime.fromisoformat(timestamp_str)
                    # Convert to naive UTC for comparison
                    timestamp = timestamp.replace(tzinfo=None)
                else:
                    continue
            except (ValueError, TypeError) as e:
                logger.warning(f"Failed to parse action timestamp: {e}")
                continue
            
            actions.append(ArtifactAction(
                artifact_id=action_info["artifact_id"],
                artifact_type=action_info["artifact_type"],
                action=action_info["action"],
                timestamp=timestamp,
            ))
    
    # Sort by timestamp
    actions.sort(key=lambda a: a.timestamp)
    return actions


def format_system_context(actions: list[ArtifactAction]) -> str:
    """Format actions as <system_context> XML block.
    
    Args:
        actions: List of artifact actions to include
    
    Returns:
        Formatted <system_context> block
    """
    lines = ["<system_context>", "Artifact actions since last response:"]
    
    for action in actions:
        # Format timestamp in a readable way
        timestamp_str = action.timestamp.strftime("%Y-%m-%d %I:%M%p")
        lines.append(f"- {action.artifact_type} ({action.artifact_id}): {action.action} at {timestamp_str}")
    
    lines.append("</system_context>")
    return "\n".join(lines)


async def build_messages_with_history(
    conversation_id: str,
    new_user_message: str,
    history_limit: int = 50,
    include_system_prompt: bool = True,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """Build messages for LLM with optional system prompt and history limiting.
    
    This is a higher-level convenience function that combines message building
    with common options like system prompt inclusion and history limiting.
    
    Args:
        conversation_id: The conversation ID
        new_user_message: The new user message to append
        history_limit: Maximum number of history messages to include
        include_system_prompt: Whether to prepend system prompt
        system_prompt: Custom system prompt (uses default if None)
    
    Returns:
        List of messages formatted for LLM API
    """
    messages = await build_messages_for_llm(conversation_id, new_user_message)
    
    # Apply history limiting if needed
    if len(messages) > history_limit:
        # Keep system messages and recent history
        system_messages = [m for m in messages if m["role"] == "system"]
        non_system = [m for m in messages if m["role"] != "system"]
        
        # Take most recent messages up to limit
        recent = non_system[-(history_limit - len(system_messages)):]
        messages = system_messages + recent
    
    # Prepend system prompt if requested
    if include_system_prompt and system_prompt:
        # Check if there's already a system message at the start
        if not messages or messages[0]["role"] != "system":
            messages.insert(0, {"role": "system", "content": system_prompt})
        else:
            # Append to existing system message
            messages[0]["content"] = f"{system_prompt}\n\n{messages[0]['content']}"
    
    return messages
