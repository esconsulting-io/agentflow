"""Validate message payloads without manufacturing conversational text."""

from typing import Any


def prepare_message_content(message: dict[str, Any]) -> None:
    """Omit empty text beside real payloads; reject messages with no payload.

    Tool calls, signed thinking, and encrypted reasoning are payloads in their
    own right. An empty text field beside them makes LiteLLM invent a placeholder
    for Anthropic, so absent text must remain absent.
    """
    if message["role"] == "tool":
        return
    content = message.get("content")
    if isinstance(content, list):
        if any(
            isinstance(block, dict) and block.get("type") == "text" and not isinstance(block.get("text"), str)
            for block in content
        ):
            raise ValueError("Message text blocks require string text")
        content = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and not block["text"].strip()
            )
        ]
        message["content"] = content
    if content is None or content == [] or isinstance(content, str) and not content.strip():
        message.pop("content", None)
        if not any(
            message.get(key) for key in ("tool_calls", "thinking_blocks", "reasoning_items", "reasoning_content")
        ):
            raise ValueError(f"{message['role']} message has no content or structured payload")
