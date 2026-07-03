"""Tests for ``PromptBlockRegistration.__post_init__`` validation.

Catches configuration mistakes at registration time (typically module
import) rather than waiting for a render call — a bad registration in
``prompts/<name>/PROMPT.py`` surfaces as a startup error with the block
name baked into the message.
"""

from __future__ import annotations

import pytest

from framework.prompts.block_registry import (
    PromptBlockCacheKey,
    PromptBlockEmpty,
    PromptBlockRegistration,
    PromptBlockRegistry,
    SkipPromptBlockCache,
    _is_same_prompt_block_source,
    wrap_prompt_block,
)


class TestCategoryValidation:
    def test_invalid_category_raises(self):
        with pytest.raises(ValueError, match="Invalid category"):
            PromptBlockRegistration(name="x", category="not-a-category")  # type: ignore[arg-type]

    def test_valid_categories_accepted(self):
        for category in ("core", "capabilities", "context"):
            PromptBlockRegistration(name="x", category=category)


class TestPromptBlockMetadataDefaults:
    def test_conversation_defaults_to_system_cached(self):
        reg = PromptBlockRegistration(name="conversation_context")

        assert reg.scope == "conversation"
        assert reg.message == "system"
        assert reg.mode == "cached"

    def test_turn_defaults_to_user_real_time(self):
        reg = PromptBlockRegistration(name="turn_context", scope="turn")

        assert reg.message == "user"
        assert reg.mode == "real_time"

    def test_invalid_mode_raises(self):
        with pytest.raises(ValueError, match="Invalid prompt block mode"):
            PromptBlockRegistration(name="turn_context", mode="realtime")  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="Invalid prompt block mode"):
            PromptBlockRegistration(name="turn_context", mode=" real_time ")  # type: ignore[arg-type]

    def test_turn_scope_rejects_system_message(self):
        with pytest.raises(ValueError, match="message must be 'user' when scope is 'turn'"):
            PromptBlockRegistration(name="turn_context", scope="turn", message="system")

    def test_invalid_name_raises(self):
        with pytest.raises(ValueError, match="Invalid prompt block name"):
            PromptBlockRegistration(name="Bad-Name")

    def test_same_source_comparison_includes_cache_scope(self):
        async def builder() -> str:
            return "value"

        user_scoped = PromptBlockRegistration(name="catalog", builder=builder, cache_scope="user")
        tenant_scoped = PromptBlockRegistration(name="catalog", builder=builder, cache_scope="tenant")

        assert not _is_same_prompt_block_source(user_scoped, tenant_scoped)

    def test_same_source_comparison_includes_agent_cache_scope(self):
        async def builder() -> str:
            return "value"

        agent_scoped = PromptBlockRegistration(name="context", builder=builder, agent_cache_scope="agent")
        shared_scoped = PromptBlockRegistration(name="context", builder=builder, agent_cache_scope="shared")

        assert not _is_same_prompt_block_source(agent_scoped, shared_scoped)

    def test_invalid_agent_cache_scope_raises(self):
        with pytest.raises(ValueError, match="Invalid agent_cache_scope"):
            PromptBlockRegistration(name="x", agent_cache_scope="global")  # type: ignore[arg-type]


class TestTTLValidation:
    def test_valid_ttls_accepted(self):
        PromptBlockRegistration(name="x", ttl=1)
        PromptBlockRegistration(name="x", ttl=3600)
        PromptBlockRegistration(name="x", ttl=None)

    @pytest.mark.parametrize("ttl", [0, -1, 3601, True, 1.5])
    def test_invalid_ttl_raises(self, ttl):
        with pytest.raises(ValueError, match="Invalid ttl.*x"):
            PromptBlockRegistration(name="x", ttl=ttl)  # type: ignore[arg-type]


class TestNoCacheScopeKeyConflict:
    def test_no_cache_alone_is_fine(self):
        PromptBlockRegistration(name="x", no_cache=True)

    def test_scope_key_alone_is_fine(self):
        PromptBlockRegistration(name="x", scope_key=lambda: "scope")

    def test_both_together_raises(self):
        # ``no_cache`` bypasses the cache entirely; ``scope_key`` caches
        # per-scope. The two intents contradict — the guard prevents a
        # registration whose ``scope_key`` would silently do nothing.
        with pytest.raises(ValueError, match="no_cache.*scope_key"):
            PromptBlockRegistration(
                name="broken_block",
                no_cache=True,
                scope_key=lambda: "scope",
            )

    def test_error_message_includes_block_name(self):
        with pytest.raises(ValueError, match="'broken_block'"):
            PromptBlockRegistration(
                name="broken_block",
                no_cache=True,
                scope_key=lambda: "scope",
            )


class TestWrapPromptBlock:
    def test_preserves_leading_indentation(self):
        # Pipeline-rendered blocks emit "  outstanding: 7" with intentional
        # two-space indentation; wrapping must not strip those spaces.
        body = "  outstanding: 7\n  overdue: 2"
        assert wrap_prompt_block("demo", body) == "<demo>\n  outstanding: 7\n  overdue: 2\n</demo>"

    def test_normalizes_surrounding_newlines(self):
        # Triple-quoted strings and Jinja templates often produce stray
        # leading/trailing newlines — those should be cleaned up.
        assert wrap_prompt_block("demo", "\n\nhello\n\n") == "<demo>\nhello\n</demo>"

    def test_strips_crlf_line_endings(self):
        # Templates pasted from Windows / CRLF sources have body bodies with
        # trailing \r\n; the wrapper must strip the carriage return so it
        # never leaks into the rendered prompt.
        wrapped = wrap_prompt_block("demo", "\r\nhello\r\n")
        assert wrapped == "<demo>\nhello\n</demo>"
        assert "\r" not in wrapped

    def test_strips_extraneous_surrounding_whitespace_when_already_wrapped(self):
        """Already-wrapped body with extraneous surrounding spaces is normalized."""
        assert wrap_prompt_block("name", "  <name>x</name>  ") == "<name>x</name>"

    def test_preserves_interior_whitespace_when_already_wrapped(self):
        """Already-wrapped body's interior content is unchanged by strip."""
        assert wrap_prompt_block("name", "<name>\n  body\n</name>") == "<name>\n  body\n</name>"

    def test_wraps_body_with_sibling_sections(self):
        body = "<name>x</name>\n<other>y</other>"
        assert wrap_prompt_block("name", body) == "<name>\n<name>x</name>\n<other>y</other>\n</name>"

    def test_strips_trailing_whitespace_from_unwrapped_body(self):
        """Non-pipeline builders that emit trailing whitespace get it cleaned before wrap."""
        assert wrap_prompt_block("name", "data\t\t\n") == "<name>\ndata\n</name>"

    def test_strips_trailing_whitespace_with_leading_indent_preserved(self):
        """Asymmetric strip: leading indent preserved, trailing whitespace cleaned."""
        assert wrap_prompt_block("name", "  outstanding: 7  \n") == "<name>\n  outstanding: 7\n</name>"


class TestControlFlowSignals:
    """``SkipPromptBlockCache`` and ``PromptBlockEmpty`` are control-flow signals.

    They inherit from :class:`BaseException` so block builders that wrap their
    work in ``except Exception:`` cannot accidentally swallow the signals.
    """

    def test_prompt_block_empty_not_caught_by_except_exception(self):
        caught_as_exception = False
        raised_through = False
        try:
            try:
                raise PromptBlockEmpty()
            except Exception:  # noqa: BLE001 — the blind catch is the behaviour under test
                caught_as_exception = True
        except PromptBlockEmpty:
            raised_through = True
        assert not caught_as_exception
        assert raised_through

    def test_skip_prompt_block_cache_not_caught_by_except_exception(self):
        caught_as_exception = False
        raised_through = False
        try:
            try:
                raise SkipPromptBlockCache(content="x", reason="r")
            except Exception:  # noqa: BLE001 — the blind catch is the behaviour under test
                caught_as_exception = True
        except SkipPromptBlockCache:
            raised_through = True
        assert not caught_as_exception
        assert raised_through


class TestPromptBlockCacheKeys:
    def test_block_invalidation_uses_structured_fields_not_colon_positions(self):
        registry = PromptBlockRegistry()
        now = 123.0
        target = PromptBlockCacheKey(
            tenant_id="tenant:a",
            user_id="auth0|user:with:colons",
            agent_name="MainAgent",
            block_name="available_skills",
        )
        other_block = PromptBlockCacheKey(
            tenant_id="tenant:a",
            user_id="auth0|user:with:colons",
            agent_name="MainAgent",
            block_name="available_tools",
        )
        other_tenant = PromptBlockCacheKey(
            tenant_id="tenant:b",
            user_id="auth0|user:with:colons",
            agent_name="MainAgent",
            block_name="available_skills",
        )
        registry._cache[target] = ("skills", now, now)
        registry._cache[other_block] = ("tools", now, now)
        registry._cache[other_tenant] = ("other", now, now)

        evicted = registry.invalidate_block_cache("available_skills", tenant_id="tenant:a")

        assert evicted == 1
        assert target not in registry._cache
        assert other_block in registry._cache
        assert other_tenant in registry._cache
