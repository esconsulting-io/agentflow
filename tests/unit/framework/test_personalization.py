from __future__ import annotations

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.context.tool_context import clear_context, set_personalization
from framework.personalization import extract_personalization, normalize_personalization_update
from framework.prompts.block_registry import prompt_block_registry
from prompts.dynamic.personalization.PROMPT import render

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_personalization_normalizer_migrates_legacy_voice_key():
    normalized = normalize_personalization_update(
        {
            "baseStyleTone": "Friendly",
            "style": "step_by_step",
            "customInstructions": " Keep it practical. ",
            "aboutUser": " CSM leader ",
        }
    )

    assert normalized == {
        "voice": "friendly",
        "style": "step-by-step",
        "customInstructions": "Keep it practical.",
        "aboutUser": "CSM leader",
    }


def test_personalization_normalizer_migrates_legacy_style_key():
    normalized = normalize_personalization_update({"baseStyleTone": "Concise"})

    assert normalized == {"style": "concise"}


def test_extract_personalization_maps_legacy_style_key():
    personalization = extract_personalization({"personalization": {"baseStyleTone": "Detailed"}})

    assert personalization == {
        "voice": "default",
        "style": "detailed",
        "customInstructions": "",
        "aboutUser": "",
    }


def test_extract_personalization_returns_prompt_ready_defaults():
    personalization = extract_personalization({"personalization": {"voice": "Friendly"}})

    assert personalization == {
        "voice": "friendly",
        "style": "default",
        "customInstructions": "",
        "aboutUser": "",
    }


@pytest.mark.asyncio
async def test_personalization_prompt_renders_main_agent_voice_and_style():
    clear_context()
    set_personalization(
        {
            "voice": "friendly",
            "style": "bullet_pointed",
            "customInstructions": "Use examples only when they help.",
            "aboutUser": "CSM leader",
        }
    )

    try:
        content = await render()
    finally:
        clear_context()

    registration = prompt_block_registry.get_block("personalization")
    assert registration is not None
    assert registration.agents == [MAIN_AGENT_NAME]
    assert "Voice: Friendly" in content
    assert "Style: Bullet-Pointed - Primarily uses clear bullet lists, sub-bullets, and scannable structure." in content
    assert "About user:" in content
    assert "CSM leader" in content
    assert "Use examples only when they help." in content


def test_personalization_prompt_cache_scope_changes_with_preferences():
    registration = prompt_block_registry.get_block("personalization")
    assert registration is not None
    assert registration.scope_key is not None

    clear_context()
    try:
        set_personalization({"voice": "friendly", "style": "balanced"})
        first_key = registration.scope_key()
        set_personalization({"voice": "friendly", "style": "concise"})
        second_key = registration.scope_key()
    finally:
        clear_context()

    assert first_key
    assert second_key
    assert first_key != second_key


def test_sub_agent_uses_configured_response_defaults_and_call_overrides():
    sub_agent = SubAgent(
        name="StyleSubAgent",
        system_prompt="Base sub-agent prompt",
        voice="friendly",
        style="balanced",
    )

    content = sub_agent._build_system_messages(request_context={})[0]["content"]

    assert "Base sub-agent prompt" in content
    assert "Voice: Friendly" in content
    assert "Style: Balanced - Smart mix of short prose + bullets/lists for both clarity and depth." in content

    overridden = sub_agent._build_system_messages(
        request_context={"_agent_response_preferences": {"voice": "candid", "style": "concise"}}
    )[0]["content"]

    assert "Voice: Candid" in overridden
    assert "Style: Concise - Short, direct, minimal words. Gets straight to the point with no fluff." in overridden
    assert "Voice: Friendly" not in overridden
