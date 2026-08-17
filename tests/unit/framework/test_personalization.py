from __future__ import annotations

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.personalization import (
    extract_personalization,
    normalize_personalization_update,
    validate_personalization_update,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_personalization_normalizer_strips_about_user():
    normalized = normalize_personalization_update({"aboutUser": " CSM leader "})

    assert normalized == {"aboutUser": "CSM leader"}


def test_personalization_update_rejects_agent_owned_response_shaping_keys():
    """Voice / style / verbosity / custom instructions are agent-owned; the
    user-settings PATCH rejects them loudly instead of silently dropping."""
    for removed_key in ("voice", "style", "verbosity", "customInstructions"):
        with pytest.raises(ValueError, match="configured per agent"):
            validate_personalization_update({removed_key: "anything"})


def test_extract_personalization_returns_identity_context_only():
    personalization = extract_personalization({"personalization": {"aboutUser": "CSM leader"}})

    assert personalization == {"aboutUser": "CSM leader", "nickname": "", "role": "", "location": ""}
    assert extract_personalization({}) is None


def test_personalization_profile_fields_round_trip():
    """The structured profile fields are accepted and surfaced by extraction."""
    validated = validate_personalization_update({"nickname": "Jay", "role": "Head of Sales", "location": "Austin, TX"})
    assert validated == {"nickname": "Jay", "role": "Head of Sales", "location": "Austin, TX"}

    extracted = extract_personalization(
        {
            "personalization": {
                "aboutUser": "CSM leader",
                "nickname": "Jay",
                "role": "Head of Sales",
                "location": "Austin",
            }
        }
    )
    assert extracted == {"aboutUser": "CSM leader", "nickname": "Jay", "role": "Head of Sales", "location": "Austin"}


def test_personalization_update_rejects_unknown_key():
    with pytest.raises(ValueError, match="Unsupported personalization setting"):
        validate_personalization_update({"pronouns": "they/them"})


def test_personalization_update_rejects_non_string_profile_field():
    with pytest.raises(ValueError, match="settings.personalization.role must be a string"):
        validate_personalization_update({"role": 42})


@pytest.mark.parametrize("field", ["nickname", "role", "location"])
def test_personalization_update_rejects_surrounding_whitespace(field: str):
    with pytest.raises(ValueError, match="must not have surrounding whitespace"):
        validate_personalization_update({field: " value "})


def test_root_agent_renders_its_own_response_defaults():
    """Response shaping is agent-owned for every agent, not just sub-agents:
    a root agent's configured voice/style/verbosity render from its config."""
    agent = Agent(
        name="RootDefaultsAgent",
        voice="candid",
        style="narrative",
        verbosity="high",
    )

    content = agent._build_system_messages(
        request_context=RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT)
    )[0]["content"]

    assert "Voice: Candid - Plainspoken, direct, and honest." in content
    assert "Style: Narrative - Use smooth prose paragraphs rather than lists." in content
    assert "Verbosity: High - Provide thorough detail, nuance, and examples when helpful." in content


def test_sub_agent_uses_configured_response_defaults_and_call_overrides():
    sub_agent = SubAgent(
        name="StyleSubAgent",
        voice="friendly",
        style="balanced",
        verbosity="low",
    )

    content = sub_agent._build_system_messages(
        request_context=RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT)
    )[0]["content"]

    assert "Voice: Friendly - Warm, approachable, and encouraging." in content
    assert "Style: Balanced - Use a natural mix of short prose and scannable lists." in content
    assert "Verbosity: Low - Keep responses brief and direct." in content

    overridden = sub_agent._build_system_messages(
        request_context=RuntimeContext(
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            agent_response_preferences={"voice": "candid", "style": "step-by-step", "verbosity": "high"},
        )
    )[0]["content"]

    assert "Voice: Candid - Plainspoken, direct, and honest." in overridden
    assert "Style: Step-by-Step - Break work into numbered sequential steps." in overridden
    assert "Verbosity: High - Provide thorough detail, nuance, and examples when helpful." in overridden
    assert "Voice: Friendly - Warm, approachable, and encouraging." not in overridden
