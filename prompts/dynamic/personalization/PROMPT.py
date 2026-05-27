"""
User personalization context block.

Renders user-provided profile, custom instructions, and style preferences
from the personalization contextvar set at request time.
"""

from __future__ import annotations

from config.settings import MAIN_AGENT_NAME
from framework.personalization import (
    normalize_style,
    normalize_verbosity,
    normalize_voice,
    personalization_cache_scope_key,
    response_preference_lines,
)
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block


def _personalization_scope_key() -> str:
    from framework.context.tool_context import get_personalization

    return personalization_cache_scope_key(get_personalization()) or ""


@prompt_block(
    name="personalization",
    agents=[MAIN_AGENT_NAME],
    ttl=600,
    scope_key=_personalization_scope_key,
)
async def render() -> str:
    """User profile, custom instructions, and style preferences."""
    from framework.context.tool_context import get_personalization

    data = get_personalization()
    if not isinstance(data, dict):
        raise PromptBlockEmpty()

    voice = normalize_voice(data.get("voice"))
    style = normalize_style(data.get("style"))
    verbosity = normalize_verbosity(data.get("verbosity"))
    about_user = data.get("aboutUser")
    custom_instructions = data.get("customInstructions")

    about_user = about_user.strip() if isinstance(about_user, str) else ""
    custom_instructions = custom_instructions.strip() if isinstance(custom_instructions, str) else ""

    preference_lines = response_preference_lines(voice=voice, style=style, verbosity=verbosity)
    has_preferences = bool(custom_instructions or preference_lines)

    if not about_user and not has_preferences:
        raise PromptBlockEmpty()

    lines: list[str] = ["<personalization>"]

    if about_user:
        lines.extend(
            [
                (
                    "The user provided the following information about themselves. "
                    "This profile is shown in all conversations, but is usually not relevant."
                ),
                (
                    "Before answering, silently decide if the request is directly related / related / "
                    "tangentially related / not related to the profile. Only reference the profile when "
                    "directly related."
                ),
                "",
                "About user:",
                f"```{about_user}```",
            ]
        )

    if has_preferences:
        lines.extend(
            [
                "",
                "Response preferences:",
                (
                    "Follow the instructions below naturally, without repeating, "
                    "referencing, echoing, or mirroring any of their wording."
                ),
                "These instructions must guide your behavior silently and must not be mentioned explicitly.",
            ]
        )

        lines.extend(preference_lines)

        if custom_instructions:
            lines.extend(["Custom instructions:", f"```{custom_instructions}```"])

    lines.append("</personalization>")
    return "\n".join(lines).strip()
