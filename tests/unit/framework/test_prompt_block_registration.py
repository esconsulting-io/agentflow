"""Tests for ``PromptBlockRegistration.__post_init__`` validation.

Catches configuration mistakes at registration time (typically module
import) rather than waiting for a render call — a bad registration in
``prompts/<name>/PROMPT.py`` surfaces as a startup error with the block
name baked into the message.
"""

from __future__ import annotations

import pytest

from framework.prompts.block_registry import PromptBlockRegistration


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

    def test_invalid_name_raises(self):
        with pytest.raises(ValueError, match="Invalid prompt block name"):
            PromptBlockRegistration(name="Bad-Name")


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
