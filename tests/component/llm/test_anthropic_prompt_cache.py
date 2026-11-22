"""Unit tests for Anthropic ephemeral prompt-cache marker application.

These guard the per-turn LLM-input construction that makes multi-turn Claude
conversations pay ~10% cached-input-token cost on turn 2+.

The system prompt stays a plain string for every consumer. When it has both an
agent-static prefix and a per-user session-static remainder, the prompt mixin
attaches a ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar (the character offset
where the agent-static prefix ends). The Anthropic cache helper is the sole
reader: it splits the string at that offset and caches the agent-static prefix
across users. Every dispatch path strips the sidecar before the provider call.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.goals.outbound_actions import GOAL_AUTONOMY_METADATA_KEY
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.llm._prompt_cache import (
    _HISTORY_ANTHROPIC_CACHE_TTL_ENV,
    _STATIC_ANTHROPIC_CACHE_TTL_ENV,
    AnthropicCacheTtls,
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _mark_content_parts_for_cache,
    _strip_system_cache_breakpoint_offset,
    _supports_anthropic_prompt_cache,
    resolve_anthropic_cache_ttls,
)
from framework.llm.litellm_service import LiteLLMService, _strip_runtime_context_marker
from framework.models.enums import ACTIVE_TURN_RUNTIME_CONTEXT_KEY, SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, ExecutionType
from framework.prompts.runtime_block_names import GOAL_MODE_PROMPT_BLOCK_NAME

pytestmark = pytest.mark.unit

# An agent-static prefix and a per-user session-static remainder. The joined
# string is what ``_build_system_messages`` emits as ``content``; the sidecar
# offset is ``len(_AGENT_STATIC)``.
_AGENT_STATIC = "BASE PROMPT"
_TENANT_STATIC = "\n\n<available_artifacts>\nArtifact catalog\n</available_artifacts>"
_SESSION_STATIC = "\n\n<current_user>\nName: Ada\n</current_user>"


def _system_message_with_sidecar(remainder: str = _SESSION_STATIC) -> dict:
    """A system message as the mixin emits it: a joined string plus the
    cache-breakpoint offset sidecar."""
    return {
        "role": "system",
        "content": _AGENT_STATIC + remainder,
        SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY: len(_AGENT_STATIC),
    }


def _system_message_with_tenant_sidecar(remainder: str = _SESSION_STATIC) -> dict:
    content = _AGENT_STATIC + _TENANT_STATIC + remainder
    return {
        "role": "system",
        "content": content,
        SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY: (len(_AGENT_STATIC), len(_AGENT_STATIC + _TENANT_STATIC)),
    }


def _count_cache_markers(content) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for part in content if isinstance(part, dict) and "cache_control" in part)


def _has_sidecar(messages) -> bool:
    return any(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY in msg for msg in messages)


@pytest.fixture(autouse=True)
def _short_ttl(monkeypatch):
    """Pin short-TTL marker so assertions on ``{"type": "ephemeral"}`` stay
    deterministic regardless of the project-wide default flipping.
    """
    monkeypatch.setenv("ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL", "5m")
    yield


def test_supports_anthropic_prompt_cache_matches_provider_prefix():
    assert _supports_anthropic_prompt_cache("anthropic/claude-sonnet-4-5-20250929") is True
    assert _supports_anthropic_prompt_cache("anthropic/claude-haiku-4-5-20251001") is True
    assert _supports_anthropic_prompt_cache("openrouter/anthropic/claude-sonnet-4.6") is True


def test_supports_anthropic_prompt_cache_rejects_other_providers_and_non_strings():
    assert _supports_anthropic_prompt_cache("openai/gpt-5.4") is False
    assert _supports_anthropic_prompt_cache("xai/grok-4") is False
    assert _supports_anthropic_prompt_cache("gemini/gemini-3.1-pro-preview") is False
    assert _supports_anthropic_prompt_cache("openrouter/openai/gpt-5.4") is False
    assert _supports_anthropic_prompt_cache("openrouter/google/gemini-3.1-pro-preview") is False
    assert _supports_anthropic_prompt_cache(None) is False
    assert _supports_anthropic_prompt_cache(123) is False  # type: ignore[arg-type]


def test_openrouter_claude_cache_defaults_to_five_minute_ttl(monkeypatch):
    monkeypatch.delenv(_STATIC_ANTHROPIC_CACHE_TTL_ENV, raising=False)
    monkeypatch.delenv(_HISTORY_ANTHROPIC_CACHE_TTL_ENV, raising=False)
    assert resolve_anthropic_cache_ttls("openrouter/anthropic/claude-sonnet-4.6") == AnthropicCacheTtls(
        static="5m", history="5m"
    )


def test_supports_anthropic_prompt_cache_gates_bedrock_on_registry_data():
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-sonnet-4-20250514-v1:0") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0") is True
    # AWS never took 3.5 Sonnet v2 prompt caching to GA; its registry spec
    # leaves supports_prompt_caching off.
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0") is False
    # Unregistered Bedrock models carry no AWS-side support evidence.
    assert _supports_anthropic_prompt_cache("bedrock/amazon.nova-pro-v1:0") is False


def test_supports_anthropic_prompt_cache_surfaces_registry_errors(monkeypatch):
    def fail_lookup(_model: str):
        raise RuntimeError("registry lookup failed")

    monkeypatch.setattr("framework.llm._prompt_cache.get_model_spec", fail_lookup)

    with pytest.raises(RuntimeError, match="registry lookup failed"):
        _supports_anthropic_prompt_cache("bedrock/anthropic.claude-sonnet-4-20250514-v1:0")


def test_mark_content_parts_wraps_bare_string():
    marked = _mark_content_parts_for_cache("You are a helpful assistant.", ttl="5m")
    assert marked == [
        {
            "type": "text",
            "text": "You are a helpful assistant.",
            "cache_control": {"type": "ephemeral"},
        }
    ]


def test_mark_content_parts_leaves_whitespace_only_string_unchanged():
    assert _mark_content_parts_for_cache("   ", ttl="5m") == "   "
    assert _mark_content_parts_for_cache("", ttl="5m") == ""


def test_mark_content_parts_tags_last_text_part_in_list():
    parts = [
        {"type": "text", "text": "first"},
        {"type": "text", "text": "second"},
    ]
    marked = _mark_content_parts_for_cache(parts, ttl="5m")
    assert marked[0] == {"type": "text", "text": "first"}
    assert marked[1] == {
        "type": "text",
        "text": "second",
        "cache_control": {"type": "ephemeral"},
    }


def test_mark_content_parts_tags_input_text_for_responses_shape():
    parts = [{"type": "input_text", "text": "developer prompt"}]
    marked = _mark_content_parts_for_cache(parts, ttl="5m")
    assert marked[0]["cache_control"] == {"type": "ephemeral"}


def test_mark_content_parts_leaves_non_text_single_part_unchanged():
    # An image-only or tool-result single part returns the original list ref.
    parts = [{"type": "image_url", "image_url": "data:image/png;base64,AAA"}]
    marked = _mark_content_parts_for_cache(parts, ttl="5m")
    assert marked is parts


def test_apply_prompt_cache_is_noop_for_openai():
    messages = [{"role": "system", "content": "prompt"}]
    assert (
        _apply_anthropic_prompt_cache(messages, "openai/gpt-5.4", ttls=resolve_anthropic_cache_ttls("openai/gpt-5.4"))
        is messages
    )


def test_apply_prompt_cache_is_noop_for_empty_message_list():
    assert (
        _apply_anthropic_prompt_cache(
            [],
            "anthropic/claude-sonnet-4-5-20250929",
            ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
        )
        == []
    )


def test_apply_prompt_cache_tags_system_message_for_bedrock_claude():
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello"},
    ]
    result = _apply_anthropic_prompt_cache(
        messages,
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-sonnet-4-20250514-v1:0"),
    )
    assert result is not messages
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_is_noop_for_uncacheable_bedrock_claude():
    messages = [{"role": "system", "content": "prompt"}]
    result = _apply_anthropic_prompt_cache(
        messages,
        "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"),
    )
    assert result is messages


def test_apply_prompt_cache_wraps_single_segment_string_for_anthropic():
    # A system message with no sidecar (single-segment prompt) is wrapped whole
    # in one cache-marked text part.
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello"},
    ]
    result = _apply_anthropic_prompt_cache(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    # Returns a new list so callers can compare by identity.
    assert result is not messages
    assert result[0] is not messages[0]
    assert result[1] is messages[1]  # untouched
    cached_parts = result[0]["content"]
    assert isinstance(cached_parts, list)
    assert len(cached_parts) == 1
    assert cached_parts[0]["text"] == "You are a helpful assistant."
    assert cached_parts[0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_tags_developer_role_for_responses_api():
    # The Responses API uses 'developer' instead of 'system'.
    items = [
        {"role": "developer", "content": "large system prompt"},
        {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
    ]
    result = _apply_anthropic_prompt_cache(
        items,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_only_tags_first_system_message():
    messages = [
        {"role": "system", "content": "first"},
        {"role": "user", "content": "q"},
        {"role": "system", "content": "second"},
    ]
    result = _apply_anthropic_prompt_cache(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    # The later system message is not re-tagged.
    assert result[2]["content"] == "second"


def test_apply_prompt_cache_skips_when_no_system_message():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    result = _apply_anthropic_prompt_cache(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    # Messages untouched; result carries the same references.
    assert len(result) == 2
    assert result[0] is messages[0]
    assert result[1] is messages[1]


# ---------------------------------------------------------------------------
# Sidecar-offset split: cross-user prefix sharing, breakpoint placement, and the
# sidecar never reaching a provider on any path.
# ---------------------------------------------------------------------------


def test_apply_prompt_cache_splits_string_at_sidecar_offset():
    # With the sidecar, the string is split at the offset into two text parts;
    # cache_control lands on the agent-static prefix only.
    result = _apply_anthropic_prompt_cache(
        [_system_message_with_sidecar(), {"role": "user", "content": "ask"}],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    parts = result[0]["content"]
    assert parts[0] == {
        "type": "text",
        "text": _AGENT_STATIC,
        "cache_control": {"type": "ephemeral"},
    }
    assert parts[1] == {"type": "text", "text": _SESSION_STATIC}
    # The split reproduces the original joined string byte-for-byte.
    assert parts[0]["text"] + parts[1]["text"] == _AGENT_STATIC + _SESSION_STATIC
    # The sidecar key never survives the split.
    assert SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY not in result[0]


def test_apply_prompt_cache_splits_string_at_multiple_sidecar_offsets():
    result = _apply_anthropic_prompt_cache(
        [_system_message_with_tenant_sidecar(), {"role": "user", "content": "ask"}],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    parts = result[0]["content"]
    assert parts == [
        {
            "type": "text",
            "text": _AGENT_STATIC,
            "cache_control": {"type": "ephemeral"},
        },
        {
            "type": "text",
            "text": _TENANT_STATIC,
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": _SESSION_STATIC},
    ]
    assert _count_cache_markers(parts) == 2
    assert SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY not in result[0]


def test_split_prefix_caches_across_users_with_breakpoint_before_identity():
    # Two users share the same agent-static base prompt but differ on identity.
    # The breakpoint sits AFTER the base prompt and BEFORE the identity, so the
    # cached agent-static segment is byte-identical across users.
    result_ada = _apply_anthropic_prompt_cache(
        [
            _system_message_with_sidecar("\n\n<current_user>\nName: Ada\n</current_user>"),
            {"role": "user", "content": "hi"},
        ],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    result_bo = _apply_anthropic_prompt_cache(
        [
            _system_message_with_sidecar("\n\n<current_user>\nName: Bo\n</current_user>"),
            {"role": "user", "content": "hi"},
        ],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )

    ada_parts = result_ada[0]["content"]
    bo_parts = result_bo[0]["content"]
    # Breakpoint is on the agent-static prefix (part 0), not the identity part.
    assert ada_parts[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in ada_parts[1]
    # The cached segment is byte-identical across users; the identity diverges.
    assert ada_parts[0] == bo_parts[0]
    assert ada_parts[1] != bo_parts[1]


def test_tenant_prefix_caches_across_users_with_breakpoint_after_catalog():
    result_ada = _apply_anthropic_prompt_cache(
        [
            _system_message_with_tenant_sidecar("\n\n<current_user>\nName: Ada\n</current_user>"),
            {"role": "user", "content": "hi"},
        ],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    result_bo = _apply_anthropic_prompt_cache(
        [
            _system_message_with_tenant_sidecar("\n\n<current_user>\nName: Bo\n</current_user>"),
            {"role": "user", "content": "hi"},
        ],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )

    ada_parts = result_ada[0]["content"]
    bo_parts = result_bo[0]["content"]
    assert ada_parts[:2] == bo_parts[:2]
    assert ada_parts[2] != bo_parts[2]
    assert _count_cache_markers(ada_parts) == 2


def test_split_prefix_uses_exactly_one_system_breakpoint():
    # The system message must carry exactly one breakpoint; the tools array
    # carries its own single breakpoint — total budget unchanged.
    tagged = _apply_anthropic_prompt_cache(
        [_system_message_with_sidecar(), {"role": "user", "content": "hi"}],
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert _count_cache_markers(tagged[0]["content"]) == 1

    tools = [{"type": "function", "function": {"name": "a"}}, {"type": "function", "function": {"name": "b"}}]
    cached_tools = _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert sum(1 for t in cached_tools if "cache_control" in t) == 1


def test_sidecar_stripped_for_anthropic_chat_dispatch():
    # Anthropic: the split drops the sidecar, and the strip pass is a no-op.
    messages = [_system_message_with_sidecar(), {"role": "user", "content": "hi"}]
    tagged = _apply_anthropic_prompt_cache(
        messages,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    dispatched = _strip_system_cache_breakpoint_offset(tagged)
    assert not _has_sidecar(dispatched)


def test_sidecar_stripped_for_non_anthropic_chat_dispatch():
    # Non-Anthropic: the cache helper is a no-op (content stays a string with the
    # sidecar), so the strip pass is what removes the key before dispatch.
    messages = [_system_message_with_sidecar(), {"role": "user", "content": "hi"}]
    tagged = _apply_anthropic_prompt_cache(
        messages, "openai/gpt-5.4", ttls=resolve_anthropic_cache_ttls("openai/gpt-5.4")
    )
    assert tagged is messages  # no-op for non-Anthropic
    dispatched = _strip_system_cache_breakpoint_offset(tagged)
    assert not _has_sidecar(dispatched)
    # Content is left a plain string for the non-Anthropic provider.
    assert dispatched[0]["content"] == _AGENT_STATIC + _SESSION_STATIC
    assert isinstance(dispatched[0]["content"], str)


def test_strip_is_noop_when_no_sidecar_present():
    messages = [{"role": "system", "content": "plain"}, {"role": "user", "content": "q"}]
    assert _strip_system_cache_breakpoint_offset(messages) is messages


# ---------------------------------------------------------------------------
# Responses path: developer item carries the sidecar through conversion, the
# Anthropic split lands on the agent-static part, and the sidecar is stripped.
# ---------------------------------------------------------------------------


def test_responses_path_carries_sidecar_onto_developer_item():
    # The conversion preserves the offset on the developer item so the Anthropic
    # split can read it; the developer content is the plain string.
    api_input = LiteLLMService._messages_to_responses_input(
        [_system_message_with_sidecar(), {"role": "user", "content": "hi"}],
        model="anthropic/claude-sonnet-4-5-20250929",
    )
    developer = next(item for item in api_input if item.get("role") == "developer")
    assert developer["content"] == _AGENT_STATIC + _SESSION_STATIC
    assert developer[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] == len(_AGENT_STATIC)


def test_responses_path_carries_runtime_context_marker_onto_developer_item():
    model = "anthropic/claude-sonnet-4-5-20250929"
    api_input = LiteLLMService._messages_to_responses_input(
        [
            _system_message_with_sidecar(),
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "request-scoped context", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
        ],
        model=model,
    )
    suffix = api_input[-1]
    assert suffix["role"] == "developer"
    assert suffix[ACTIVE_TURN_RUNTIME_CONTEXT_KEY] is True

    tagged = _apply_anthropic_prompt_cache(api_input, model, ttls=resolve_anthropic_cache_ttls(model))
    tagged = _apply_anthropic_history_cache(tagged, model, ttls=resolve_anthropic_cache_ttls(model))
    dispatched = _strip_runtime_context_marker(_strip_system_cache_breakpoint_offset(tagged))
    assert ACTIVE_TURN_RUNTIME_CONTEXT_KEY not in dispatched[-1]


def test_responses_path_anthropic_breaks_at_agent_static_developer_part():
    # On the Responses path for Anthropic, the split lands on the first
    # (agent-static) part and the sidecar is stripped before dispatch.
    model = "anthropic/claude-sonnet-4-5-20250929"
    api_input = LiteLLMService._messages_to_responses_input(
        [_system_message_with_sidecar(), {"role": "user", "content": "hi"}],
        model=model,
    )
    tagged = _apply_anthropic_prompt_cache(api_input, model, ttls=resolve_anthropic_cache_ttls(model))
    dispatched = _strip_system_cache_breakpoint_offset(tagged)
    developer = next(item for item in dispatched if item.get("role") == "developer")
    parts = developer["content"]
    assert parts[0]["text"] == _AGENT_STATIC
    assert parts[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in parts[1]
    assert parts[1]["text"] == _SESSION_STATIC
    assert not _has_sidecar(dispatched)


def test_responses_path_non_anthropic_developer_item_is_a_plain_string():
    # Non-Anthropic Responses dispatch: the cache helper is a no-op, the strip
    # removes the sidecar, and the developer item content stays a plain string.
    model = "openai/gpt-5.4"
    api_input = LiteLLMService._messages_to_responses_input(
        [_system_message_with_sidecar(), {"role": "user", "content": "hi"}],
        model=model,
    )
    dispatched = _strip_system_cache_breakpoint_offset(api_input)
    developer = next(item for item in dispatched if item.get("role") == "developer")
    assert developer["content"] == _AGENT_STATIC + _SESSION_STATIC
    assert isinstance(developer["content"], str)
    assert not _has_sidecar(dispatched)


# ---------------------------------------------------------------------------
# _build_system_messages contract: plain string content + sidecar offset.
# ---------------------------------------------------------------------------


class _PromptHost(PromptMixin):
    def __init__(self, system_prompt: str = "SHARED BASE PROMPT") -> None:
        self.name = "CatalogSplitAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "agent-db-id"
        self.system_prompt = system_prompt
        self.config = SimpleNamespace(
            custom_instructions=None,
            max_turns=None,
            model_fields_set=set(),
            style=None,
            verbosity=None,
            voice=None,
        )

    def list_sub_agents(self) -> list[str]:
        return []


def test_build_system_messages_string_content_with_sidecar_offset():
    # Both layers present (agent-static base prompt + per-user session-static):
    # content is a plain string and the sidecar offset equals len(agent_static).
    sub_agent = SubAgent(name="SplitSubAgent")

    msg_ada = sub_agent._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            user_email="ada@example.com",
            system_prompt_override="SHARED BASE PROMPT",
        )
    )[0]
    msg_bo = sub_agent._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Bo",
            user_email="bo@example.com",
            system_prompt_override="SHARED BASE PROMPT",
        )
    )[0]

    content = msg_ada["content"]
    assert isinstance(content, str)
    offset = msg_ada[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert offset == len("SHARED BASE PROMPT")
    # The prefix is exactly the agent-static base prompt; the remainder is the
    # "\n\n"-led session-static block carrying per-user identity.
    assert content[:offset] == "SHARED BASE PROMPT"
    assert content[offset:].startswith("\n\n")
    assert "Ada" in content[offset:]
    assert "Ada" not in content[:offset]

    # Cross-user: prefix + offset are byte-identical, remainder diverges.
    assert msg_bo["content"][: msg_bo[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]] == content[:offset]
    assert msg_ada[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] == msg_bo[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert msg_ada["content"] != msg_bo["content"]


def test_build_system_messages_adds_tenant_catalog_breakpoint_before_user_context():
    host = _PromptHost()
    shared_blocks = {
        "available_artifacts": "<available_artifacts>Artifacts</available_artifacts>",
        "available_skills": "<available_skills>Skills</available_skills>",
        "available_knowledge_bases": "<available_knowledge_bases>Ada KB</available_knowledge_bases>",
        "user_memory": "<user_memory>Ada memory</user_memory>",
    }
    msg_ada = host._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            runtime_prompt_blocks=shared_blocks,
        )
    )[0]
    msg_bo = host._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Bo",
            runtime_prompt_blocks={
                **shared_blocks,
                "available_knowledge_bases": "<available_knowledge_bases>Bo KB</available_knowledge_bases>",
                "user_memory": "<user_memory>Bo memory</user_memory>",
            },
        )
    )[0]

    offsets = msg_ada[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert isinstance(offsets, tuple)
    assert len(offsets) == 2
    _, tenant_offset = offsets
    assert msg_ada["content"][:tenant_offset] == msg_bo["content"][:tenant_offset]
    assert "<available_artifacts>" in msg_ada["content"][:tenant_offset]
    assert "<available_skills>" in msg_ada["content"][:tenant_offset]
    assert "<available_knowledge_bases>" not in msg_ada["content"][:tenant_offset]
    assert "<current_user>" not in msg_ada["content"][:tenant_offset]
    assert msg_ada["content"].endswith("<user_memory>Ada memory</user_memory>")


def test_build_system_messages_uses_single_tenant_breakpoint_when_agent_static_empty():
    host = _PromptHost()

    msg = host._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            system_prompt_override="   ",
            runtime_prompt_blocks={
                "available_artifacts": "<available_artifacts>Artifacts</available_artifacts>",
                "user_memory": "<user_memory>Ada memory</user_memory>",
            },
        )
    )[0]

    offset = msg[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert isinstance(offset, int)
    assert 0 < offset < len(msg["content"])
    cached_prefix = msg["content"][:offset]
    assert '<agent_invocation mode="direct">' in cached_prefix
    assert cached_prefix.endswith("<available_artifacts>Artifacts</available_artifacts>")
    assert msg["content"][offset:].startswith("\n\n<current_user>")


def test_build_system_messages_orders_tenant_catalog_prefix_deterministically():
    host = _PromptHost()
    blocks = {
        "available_skills": "<available_skills>Skills</available_skills>",
        "available_artifacts": "<available_artifacts>Artifacts</available_artifacts>",
        "background_delegation": "<background_delegation>Delegate</background_delegation>",
        "available_knowledge_bases": "<available_knowledge_bases>KBs</available_knowledge_bases>",
    }
    reversed_blocks = dict(reversed(list(blocks.items())))

    msg = host._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            runtime_prompt_blocks=blocks,
            system_prompt_override="SHARED BASE PROMPT",
        )
    )[0]
    msg_reversed = host._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            runtime_prompt_blocks=reversed_blocks,
            system_prompt_override="SHARED BASE PROMPT",
        )
    )[0]

    _, tenant_offset = msg[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    _, reversed_tenant_offset = msg_reversed[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    tenant_prefix = msg["content"][:tenant_offset]
    assert tenant_prefix == msg_reversed["content"][:reversed_tenant_offset]
    assert tenant_prefix.index("<available_artifacts>") < tenant_prefix.index("<available_skills>")
    assert tenant_prefix.index("<available_skills>") < tenant_prefix.index("<background_delegation>")


_WIKI_A = '<available_wiki>\n  <root_pages>\n    <page path="alpha.md" />\n  </root_pages>\n</available_wiki>'
_WIKI_B = '<available_wiki>\n  <root_pages>\n    <page path="beta.md" />\n  </root_pages>\n</available_wiki>'


def _wiki_system_message(wiki: str | None) -> dict:
    """Build the system message for an agent that does (or does not) receive
    the ``available_wiki`` block."""
    blocks = {
        "available_artifacts": "<available_artifacts>Artifacts</available_artifacts>",
        "available_knowledge_bases": "<available_knowledge_bases>Ada KB</available_knowledge_bases>",
        "user_memory": "<user_memory>Ada memory</user_memory>",
    }
    if wiki is not None:
        blocks["available_wiki"] = wiki
    return _PromptHost()._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            runtime_prompt_blocks=blocks,
        )
    )[0]


def test_wiki_listing_renders_after_the_tenant_static_breakpoint():
    """The listing is owner-scoped, so it belongs in the per-user session region.

    It is still inside the cached system message -- it just sits after the
    tenant breakpoint, next to the other owner-scoped catalog block
    (``<available_knowledge_bases>``). Putting it before that breakpoint made
    the tenant-shared segment differ per user, so no two users of a tenant
    could ever read each other's cached tenant prefix.
    """
    msg = _wiki_system_message(_WIKI_A)

    _, tenant_offset = msg[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    tenant_prefix = msg["content"][:tenant_offset]
    session_region = msg["content"][tenant_offset:]
    assert _WIKI_A not in tenant_prefix
    assert _WIKI_A in session_region
    # The tenant-shared segment keeps the blocks that are identical for every
    # user of the tenant.
    assert "<available_artifacts>" in tenant_prefix
    # ...and the listing sits with the other owner-scoped catalog block.
    assert "<available_knowledge_bases>" in session_region


def test_agent_without_wiki_block_gets_no_listing_in_the_system_prefix():
    msg = _wiki_system_message(None)

    assert "<available_wiki>" not in msg["content"]
    _, tenant_offset = msg[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert "<available_artifacts>" in msg["content"][:tenant_offset]


def test_unchanged_wiki_rerenders_identical_bytes_and_a_wiki_edit_moves_only_the_session_region():
    first = _wiki_system_message(_WIKI_A)
    again = _wiki_system_message(_WIKI_A)
    edited = _wiki_system_message(_WIKI_B)

    assert first["content"] == again["content"]
    assert first[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] == again[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]

    agent_offset, tenant_offset = first[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    edited_agent_offset, edited_tenant_offset = edited[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    # Both cached breakpoints survive a wiki edit unchanged: the edit lands in
    # the session region after them, so a tenant keeps reading its shared
    # prefix and only the tail of the system message re-caches.
    assert edited_agent_offset == agent_offset
    assert edited_tenant_offset == tenant_offset
    assert edited["content"][:tenant_offset] == first["content"][:tenant_offset]
    assert edited["content"][tenant_offset:] != first["content"][tenant_offset:]


def test_build_system_messages_omits_sidecar_for_single_segment():
    # Only the session-static layer is present (empty base prompt): a single
    # segment, so no sidecar and content is a plain string.
    sub_agent = SubAgent(name="EmptyBaseSubAgent")

    msg = sub_agent._build_system_messages(
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            system_prompt_override="   ",
        )
    )[0]
    assert isinstance(msg["content"], str)
    assert SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY not in msg


# ---------------------------------------------------------------------------
# Goal-mode guidance placement.
#
# The static goal-mode guidance used to be appended to the live user turn
# inside ``<system_reminders>``. Reminders are not persisted into replay input,
# so the next rebuild of that same turn dropped ~5 KB and the previous
# request's own last block changed -- one turn of cached history lost per
# goal-mode turn. It now renders in the per-conversation session region of the
# system prefix, after both static breakpoints, where its bytes are a pure
# function of the goal's autonomy and therefore fixed for the life of the goal.
# ---------------------------------------------------------------------------


def _goal_snapshot(autonomy: str | None = None) -> GoalSnapshot:
    moment = datetime(2026, 6, 18, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Contact A",
            status="in_progress",
            version=2,
            created_at=moment,
            updated_at=moment,
            extra_metadata={} if autonomy is None else {GOAL_AUTONOMY_METADATA_KEY: autonomy},
        )
    )


def _goal_mode_system_message(snapshot: GoalSnapshot | None) -> dict:
    """Build the system message for a conversation with (or without) a goal."""
    request_context = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_name="Ada",
        runtime_prompt_blocks={
            "available_artifacts": "<available_artifacts>Artifacts</available_artifacts>",
            "available_knowledge_bases": "<available_knowledge_bases>Ada KB</available_knowledge_bases>",
            "user_memory": "<user_memory>Ada memory</user_memory>",
        },
    )
    if snapshot is not None:
        add_goal_prompt_blocks(request_context, snapshot=snapshot)
    return _PromptHost()._build_system_messages(request_context=request_context)[0]


def test_goal_mode_guidance_renders_in_the_session_region_after_both_breakpoints():
    msg = _goal_mode_system_message(_goal_snapshot())

    agent_offset, tenant_offset = msg[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    content = msg["content"]
    assert f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>" in content
    # Present, and strictly after both static breakpoints: neither cached
    # segment may depend on whether a goal is running.
    assert f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>" not in content[:tenant_offset]
    assert content.index(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") > tenant_offset > agent_offset
    # It shares the session region with the other per-conversation content.
    session_region = content[tenant_offset:]
    assert "<current_user>" in session_region
    assert "<user_memory>Ada memory</user_memory>" in session_region


def test_conversation_without_an_active_goal_gets_no_goal_mode_guidance():
    msg = _goal_mode_system_message(None)

    assert f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>" not in msg["content"]
    assert "This conversation has an active user goal." not in msg["content"]


def test_goal_state_never_moves_the_agent_static_or_tenant_static_segments():
    with_goal = _goal_mode_system_message(_goal_snapshot())
    without_goal = _goal_mode_system_message(None)

    goal_agent_offset, goal_tenant_offset = with_goal[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    plain_agent_offset, plain_tenant_offset = without_goal[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]

    assert goal_agent_offset == plain_agent_offset
    assert goal_tenant_offset == plain_tenant_offset
    # Both cached prefixes are byte-identical whether or not a goal is running,
    # so starting a goal re-caches only the session region.
    assert with_goal["content"][:goal_tenant_offset] == without_goal["content"][:plain_tenant_offset]
    assert with_goal["content"][goal_tenant_offset:] != without_goal["content"][plain_tenant_offset:]


def test_unchanged_goal_rerenders_identical_system_bytes_and_autonomy_moves_only_the_session_region():
    first = _goal_mode_system_message(_goal_snapshot())
    again = _goal_mode_system_message(_goal_snapshot())
    autonomous = _goal_mode_system_message(_goal_snapshot(autonomy="autonomous"))

    # Byte-stable while the goal state is unchanged: this is the whole point.
    assert first["content"] == again["content"]
    assert first[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] == again[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]

    _, tenant_offset = first[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    _, autonomous_tenant_offset = autonomous[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY]
    assert autonomous_tenant_offset == tenant_offset
    assert autonomous["content"][:tenant_offset] == first["content"][:tenant_offset]
    assert autonomous["content"][tenant_offset:] != first["content"][tenant_offset:]
    assert "The user pre-approved direct outbound actions" in autonomous["content"]


def test_delegated_sub_agent_keeps_the_goal_mode_guidance_in_its_system_prefix():
    """A sub-agent holding goal tools must still be taught the goal contract.

    Chat preparation records its prepared-block ledger before the goal block is
    written, so ``for_child_agent`` does not strip the guidance, and the session
    region renders for a delegated invocation as well as a direct one.
    """
    parent = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_name="Ada",
        runtime_prompt_blocks={"company_context": "<company_context>Acme</company_context>"},
    )
    parent.set_prepared_runtime_prompt_block_names(["company_context"])
    add_goal_prompt_blocks(parent, snapshot=_goal_snapshot())

    child = parent.for_child_agent()

    assert child.agent_invocation_mode is AgentInvocationMode.DELEGATED
    # The parent-owned block is stripped; the goal contract is not.
    assert list(child.runtime_prompt_blocks) == [GOAL_MODE_PROMPT_BLOCK_NAME]

    msg = _PromptHost()._build_system_messages(request_context=child)[0]
    assert f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>" in msg["content"]
    assert "<current_user>" not in msg["content"]
