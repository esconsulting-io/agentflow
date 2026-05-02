"""Unit tests for the page-context routing split in ``PromptMixin``.

Before this change, the rendered ``page_context`` block landed in the
tier-2 session-static section of the system prompt, which meant the system
message byte-changed every time the user navigated to a different page.
That invalidated OpenAI's automatic prompt cache and our Anthropic
``cache_control`` breakpoint on the system message on every navigation.

The split routes ``page`` to the per-turn runtime context layer
(injected on the latest user message) instead, so:

- The system message byte-stays stable across user navigation
- OpenAI's automatic prompt cache stays hot
- Anthropic's ``cache_control: ephemeral`` breakpoint on the system
  message does not invalidate on page changes
- The LLM still sees the current page context, just on the user turn
  instead of the system prefix
"""

from __future__ import annotations

import pytest

from framework.agents._prompt_mixin import PromptMixin
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


class _MixinHost(PromptMixin):
    """Minimal stub that surfaces PromptMixin methods without pulling in Agent."""

    def __init__(self):
        self._include_datetime: bool | None = None
        self.name = "PromptAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "agent-db-id"


# ---------------------------------------------------------------------------
# _build_session_context_block filtering
# ---------------------------------------------------------------------------


def test_session_context_block_excludes_page_runtime_block():
    host = _MixinHost()
    request_context = {
        "user_name": "Ada",
        "user_email": "ada@example.com",
        "runtime_prompt_blocks": {
            "page": "<page_context>\n  page: dashboard (home)\n</page_context>",
            "crm_context": "<crm>crm-data</crm>",
        },
    }
    result = host._build_session_context_block(request_context)
    assert result is not None
    # Stable session content present
    assert "<current_user>" in result
    assert "Name: Ada" in result
    assert "crm-data" in result
    # Per-request page content is NOT in the system block
    assert "page_context" not in result
    assert "dashboard" not in result


def test_session_context_block_is_stable_across_page_changes():
    """Two requests with the same stable context but different page values
    must produce byte-identical system blocks.
    """
    host = _MixinHost()
    stable_blocks = {"crm_context": "<crm>crm-data</crm>"}
    req_a = {
        "user_name": "Ada",
        "user_email": "ada@example.com",
        "runtime_prompt_blocks": {**stable_blocks, "page": "<page_context>A</page_context>"},
    }
    req_b = {
        "user_name": "Ada",
        "user_email": "ada@example.com",
        "runtime_prompt_blocks": {**stable_blocks, "page": "<page_context>B</page_context>"},
    }

    block_a = host._build_session_context_block(req_a)
    block_b = host._build_session_context_block(req_b)
    assert block_a == block_b  # byte-identical → prompt cache stays hot


def test_session_context_block_none_when_only_page_and_no_identity():
    host = _MixinHost()
    request_context = {
        "runtime_prompt_blocks": {
            "page": "<page_context>A</page_context>",
        },
    }
    # With no stable content, the session block should be None so the
    # system prompt assembly skips an empty tier-2 section.
    assert host._build_session_context_block(request_context) is None


def test_session_context_block_keeps_non_reminder_runtime_blocks():
    host = _MixinHost()
    request_context = {
        "runtime_prompt_blocks": {
            "crm_context": "<crm>crm</crm>",
            "memory_context": "<memory>mem</memory>",
            "personalization": "<personalization>tone=default</personalization>",
        },
    }
    result = host._build_session_context_block(request_context)
    assert result is not None
    assert "crm" in result
    assert "mem" in result
    assert "personalization" in result


@pytest.mark.asyncio
async def test_prepare_request_context_filters_configurable_session_blocks_from_snapshot():
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="optional_context",
                tier="session",
                agents=["PromptAgent"],
                content="<optional>enabled by config</optional>",
                configurable=True,
            )
        )
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="selected_context",
                tier="session",
                agents=["PromptAgent"],
                content="<selected>enabled by config</selected>",
                configurable=True,
            )
        )
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="automatic_context",
                tier="session",
                agents=["PromptAgent"],
                content="<automatic>always included</automatic>",
                configurable=False,
            )
        )

        host = _MixinHost()
        prepared = await host._prepare_request_context(
            {
                "prompt_configs": {"agent-db-id": {"block_ids": ["selected_context"]}},
                "_context_snapshots": {
                    "PromptAgent": {
                        "optional_context": "<optional>enabled by config</optional>",
                        "selected_context": "<selected>enabled by config</selected>",
                        "automatic_context": "<automatic>always included</automatic>",
                    }
                },
            },
            ExecutionContext(call_id="call-1"),
        )
    finally:
        prompt_block_registry._blocks = snapshot

    assert prepared["runtime_prompt_blocks"] == {
        "selected_context": "<selected>enabled by config</selected>",
        "automatic_context": "<automatic>always included</automatic>",
    }


@pytest.mark.asyncio
async def test_prepare_request_context_keeps_session_defaults_for_agent_tier_only_prompt_config():
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="catalog_context",
                tier="session",
                agents=["PromptAgent"],
                content="<catalog>default enabled</catalog>",
                configurable=True,
            )
        )
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="automatic_context",
                tier="session",
                agents=["PromptAgent"],
                content="<automatic>always included</automatic>",
                configurable=False,
            )
        )

        host = _MixinHost()
        prepared = await host._prepare_request_context(
            {
                "prompt_configs": {"agent-db-id": {"block_ids": ["role", "communication"]}},
                "_context_snapshots": {
                    "PromptAgent": {
                        "catalog_context": "<catalog>default enabled</catalog>",
                        "automatic_context": "<automatic>always included</automatic>",
                    }
                },
            },
            ExecutionContext(call_id="call-1"),
        )
    finally:
        prompt_block_registry._blocks = snapshot

    assert prepared["runtime_prompt_blocks"] == {
        "catalog_context": "<catalog>default enabled</catalog>",
        "automatic_context": "<automatic>always included</automatic>",
    }


@pytest.mark.asyncio
async def test_prepare_request_context_routes_turn_prompt_blocks_to_user_prefix():
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="turn_evidence",
                tier="session",
                agents=["PromptAgent"],
                content="selected account facts",
                scope="turn",
            )
        )

        host = _MixinHost()
        prepared = await host._prepare_request_context(
            {
                "_context_snapshots": {
                    "PromptAgent": {
                        "turn_evidence": "<turn_evidence>\nselected account facts\n</turn_evidence>",
                    }
                },
            },
            ExecutionContext(call_id="call-1"),
        )
    finally:
        prompt_block_registry._blocks = snapshot

    assert prepared["runtime_prompt_blocks"] == {}
    assert prepared["_user_prompt_prefix_blocks"] == [
        "<turn_evidence>\nselected account facts\n</turn_evidence>",
    ]


@pytest.mark.asyncio
async def test_prepare_request_context_honors_dynamic_prompt_block_metadata_override():
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="overridden_context",
                tier="session",
                agents=["PromptAgent"],
                content="context",
            )
        )

        host = _MixinHost()
        prepared = await host._prepare_request_context(
            {
                "_prompt_block_overrides": {
                    "overridden_context": {
                        "enabled": True,
                        "message": "user",
                        "scope": "turn",
                        "tags": ["reminder"],
                    }
                },
                "_context_snapshots": {
                    "PromptAgent": {
                        "overridden_context": "<overridden_context>\ncontext\n</overridden_context>",
                    }
                },
            },
            ExecutionContext(call_id="call-1"),
        )
    finally:
        prompt_block_registry._blocks = snapshot

    assert prepared["runtime_prompt_blocks"] == {}
    assert prepared["_user_prompt_reminder_blocks"] == [
        "<overridden_context>\ncontext\n</overridden_context>",
    ]


# ---------------------------------------------------------------------------
# _extract_runtime_block
# ---------------------------------------------------------------------------


def test_extract_runtime_block_returns_content_when_present():
    reminder = PromptMixin._extract_runtime_block(
        {"runtime_prompt_blocks": {"page": "<page_context>home</page_context>"}},
        "page",
    )
    assert reminder == "<page_context>home</page_context>"


def test_extract_runtime_block_returns_none_when_no_request_context():
    assert PromptMixin._extract_runtime_block(None, "page") is None
    assert PromptMixin._extract_runtime_block({}, "page") is None


def test_extract_runtime_block_returns_none_when_runtime_blocks_missing():
    assert PromptMixin._extract_runtime_block({"user_name": "Ada"}, "page") is None


def test_extract_runtime_block_returns_none_when_key_missing():
    assert PromptMixin._extract_runtime_block({"runtime_prompt_blocks": {"crm_context": "c"}}, "page") is None


def test_extract_runtime_block_returns_none_for_non_string_value():
    assert PromptMixin._extract_runtime_block({"runtime_prompt_blocks": {"page": {"x": 1}}}, "page") is None


def test_extract_runtime_block_returns_none_for_whitespace_only():
    assert PromptMixin._extract_runtime_block({"runtime_prompt_blocks": {"page": "   \n  "}}, "page") is None


def test_extract_runtime_block_strips_surrounding_whitespace():
    reminder = PromptMixin._extract_runtime_block(
        {"runtime_prompt_blocks": {"page": "\n  <page_context>home</page_context>  \n"}},
        "page",
    )
    assert reminder == "<page_context>home</page_context>"


def test_extract_runtime_block_works_for_selection_key_too():
    reminder = PromptMixin._extract_runtime_block(
        {"runtime_prompt_blocks": {"selection": "<selection_context>acct_123</selection_context>"}},
        "selection",
    )
    assert reminder == "<selection_context>acct_123</selection_context>"


# ---------------------------------------------------------------------------
# _build_runtime_system_context_blocks integration
# ---------------------------------------------------------------------------


def test_runtime_system_context_includes_page_when_present():
    host = _MixinHost()
    context_blocks = host._build_runtime_system_context_blocks(
        {
            "runtime_prompt_blocks": {"page": "<page_context>dash</page_context>"},
            "include_datetime": False,
        }
    )
    # No datetime context (disabled), only the page context.
    assert len(context_blocks) == 1
    assert "<page_context>dash</page_context>" in context_blocks[0]


def test_runtime_system_context_includes_both_datetime_and_page():
    host = _MixinHost()
    context_blocks = host._build_runtime_system_context_blocks(
        {
            "runtime_prompt_blocks": {"page": "<page_context>dash</page_context>"},
            "include_datetime": True,
        }
    )
    assert len(context_blocks) == 2
    datetime_context = next(block for block in context_blocks if "<datetime>" in block)
    page_context = next(block for block in context_blocks if "<page_context>" in block)
    assert "<datetime>" in datetime_context
    assert "<page_context>dash</page_context>" in page_context


def test_runtime_system_context_skips_page_when_absent():
    host = _MixinHost()
    context_blocks = host._build_runtime_system_context_blocks(
        {
            "runtime_prompt_blocks": {"crm_context": "<crm>crm</crm>"},
            "include_datetime": False,
        }
    )
    assert context_blocks == []


# ---------------------------------------------------------------------------
# Full round-trip via _inject_runtime_context_into_messages
# ---------------------------------------------------------------------------


def test_inject_runtime_context_puts_page_in_latest_user_message():
    host = _MixinHost()
    messages = [
        {"role": "system", "content": "stable system prefix"},
        {"role": "user", "content": "what's on this page?"},
    ]
    request_context = {
        "runtime_prompt_blocks": {"page": "<page_context>home</page_context>"},
        "include_datetime": False,
    }
    updated = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=request_context,
    )
    # System stays byte-identical.
    assert updated[0]["content"] == "stable system prefix"
    # Page context lands on the user message.
    user_content = updated[1]["content"]
    assert "what's on this page?" in user_content
    assert "<system_context>" in user_content
    assert "<page_context>home</page_context>" in user_content


def test_inject_runtime_context_prepends_user_prompt_blocks_and_appends_context():
    host = _MixinHost()
    messages = [
        {"role": "system", "content": "stable system prefix"},
        {"role": "user", "content": "what should I do?"},
    ]
    request_context = {
        "include_datetime": False,
        "_user_prompt_prefix_blocks": ["<selected_account>\nAcme\n</selected_account>"],
        "_user_prompt_reminder_blocks": ["<datetime>\nToday\n</datetime>"],
    }

    updated = host._inject_runtime_context_into_messages(
        messages=messages,
        request_context=request_context,
    )

    user_content = updated[1]["content"]
    assert user_content.startswith("<selected_account>")
    assert "what should I do?" in user_content
    assert user_content.endswith("</system_reminders>")
    assert "<datetime>\nToday\n</datetime>" in user_content
    assert "<system_reminders>" in user_content
