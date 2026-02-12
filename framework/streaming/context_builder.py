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

    Reads from conversation_parts and reconstructs the LLM history,
    injecting artifact action context between turns.

    Args:
        conversation_id: The conversation ID
        new_user_message: The new user message to append

    Returns:
        List of messages formatted for LLM API (role, content dicts)
    """
    from framework.agents.agent import Agent

    # 1. Rebuild LLM history from conversation_parts
    history = await Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None)
    # Normalize role enums to strings
    for h in history:
        if hasattr(h.get("role"), "value"):
            h["role"] = h["role"].value

    # 2. Load all artifacts with their states
    artifacts_data = await ArtifactService.get_artifacts_for_context(conversation_id)

    # 3. Build action timeline from artifact states
    actions = extract_artifact_actions(artifacts_data)

    # 4. Load parts to get timestamps for artifact action injection
    root_parts = await ConversationService.get_conversation_parts(conversation_id, parent_call_id=None, limit=10000)

    # Root user message timestamps (one per user turn)
    user_times: list[datetime] = [p.started_at for p in root_parts if p.part_type == "user" and p.started_at]

    # Root assistant "turn" timestamps (one per assistant call_id).
    # Root agent output is persisted as multiple segments; we take the latest segment timestamp per call_id.
    call_order: list[str] = []
    max_time_by_call_id: dict[str, datetime] = {}
    for p in root_parts:
        if p.part_type != "agent" or not p.call_id or not p.started_at:
            continue
        if p.call_id not in max_time_by_call_id:
            call_order.append(p.call_id)
            max_time_by_call_id[p.call_id] = p.started_at
        else:
            if p.started_at > max_time_by_call_id[p.call_id]:
                max_time_by_call_id[p.call_id] = p.started_at
    agent_times: list[datetime] = [max_time_by_call_id[cid] for cid in call_order if cid in max_time_by_call_id]

    # 5. Inject <system_context> tags between turns based on artifact actions
    result: list[dict[str, Any]] = []
    prev_assistant_time: datetime | None = None
    user_idx = 0
    agent_idx = 0

    for msg in history:
        role = msg.get("role", "")
        if role == "assistant":
            if agent_idx < len(agent_times):
                prev_assistant_time = agent_times[agent_idx]
                agent_idx += 1
            result.append(msg)
        elif role == "user":
            content = msg.get("content", "")
            user_time = user_times[user_idx] if user_idx < len(user_times) else None
            user_idx += 1
            if prev_assistant_time and actions:
                if user_time:
                    relevant_actions = [
                        a for a in actions
                        if prev_assistant_time < a.timestamp < user_time
                    ]
                    if relevant_actions:
                        context_block = format_system_context(relevant_actions)
                        content = f"{context_block}\n\n{content}"
            result.append({"role": "user", "content": content})
        else:
            result.append(msg)

    # 6. Handle new user message (check for actions since last assistant)
    if prev_assistant_time and actions:
        recent_actions = [a for a in actions if a.timestamp > prev_assistant_time]
        if recent_actions:
            context_block = format_system_context(recent_actions)
            new_user_message = f"{context_block}\n\n{new_user_message}"

    result.append({"role": "user", "content": new_user_message})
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
