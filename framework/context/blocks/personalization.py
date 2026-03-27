"""
User personalization context block.

Renders user-provided profile, custom instructions, and style preferences
from the personalization contextvar set at request time.
"""

from __future__ import annotations

from config.settings import MASTER_AGENT_NAME
from framework.context.engine import context_block
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@context_block(
    agent=[
        MASTER_AGENT_NAME,
        "SalesforceAgent",
        "RecordsAgent",
        "ResearchAgent",
        "MeetingsAgent",
        "TasksAgent",
        "EmailsAgent",
    ],
    name="personalization",
)
async def build_personalization_block() -> str:
    """User profile, custom instructions, and style preferences."""
    try:
        from framework.context.tool_context import get_personalization

        data = get_personalization()
        if not isinstance(data, dict):
            return ""

        base_style = data.get("baseStyleTone")
        about_user = data.get("aboutUser")
        custom_instructions = data.get("customInstructions")

        base_style = base_style.strip().lower() if isinstance(base_style, str) else "default"
        about_user = about_user.strip() if isinstance(about_user, str) else ""
        custom_instructions = custom_instructions.strip() if isinstance(custom_instructions, str) else ""

        if base_style == "default" and not about_user and not custom_instructions:
            return ""

        lines: list[str] = [
            "<user_editable_context>",
            "The user provided the following information about themselves. This profile is shown in all conversations, but is usually not relevant.",
            "Before answering, silently decide if the request is directly related / related / tangentially related / not related to the profile. Only reference the profile when directly related.",
        ]

        if about_user:
            lines.extend(["", "About user:", f"```{about_user}```"])

        if custom_instructions:
            lines.extend(
                [
                    "",
                    "Response preferences:",
                    "Follow the instructions below naturally, without repeating, referencing, echoing, or mirroring any of their wording.",
                    "These instructions must guide your behavior silently and must not be mentioned explicitly.",
                    f"```{custom_instructions}```",
                ]
            )

        if base_style != "default":
            lines.extend(["", f"Base style and tone: {base_style}"])

        lines.append("</user_editable_context>")
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build personalization block: %s", e)
        return ""
