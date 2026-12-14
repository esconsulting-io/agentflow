"""Conversation history and output token limits for an agent turn."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from config.settings import (
    HISTORY_COMPACTION_THRESHOLD_PCT,
    HISTORY_KEEP_MESSAGES,
    HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS,
    HISTORY_SUMMARY_MAX_TOKENS,
    HISTORY_SUMMARY_TIMEOUT_SECONDS,
)
from framework.llm.model_registry import get_model_context_window, model_max_output_tokens
from framework.observability.enhanced_logger import get_logger

logger = get_logger()

# A missing model-registry entry is a configuration failure. Keep history
# bounded until the registry is repaired instead of allowing an uncapped tail
# to reach an unknown provider context window.
UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS = 16_000


class MemoryConfig(BaseModel):
    """Configuration for conversation memory management."""

    keep_messages: int = HISTORY_KEEP_MESSAGES
    recent_user_messages_max_tokens: int = HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS
    summary_max_tokens: int = HISTORY_SUMMARY_MAX_TOKENS
    summary_timeout_seconds: float = HISTORY_SUMMARY_TIMEOUT_SECONDS
    compaction_threshold_pct: float = HISTORY_COMPACTION_THRESHOLD_PCT

    @classmethod
    def from_agent(cls, agent: Any) -> MemoryConfig:
        """Create MemoryConfig from an Agent's configuration."""
        cfg = agent.config
        return cls(
            keep_messages=cfg.keep_messages,
        )

    def compaction_limit_for(self, model: str) -> tuple[int, int]:
        """Return the active context window and configured compaction limit."""
        window = self.context_window_for(model)
        return window, int(window * self.compaction_threshold_pct / 100)

    def output_token_limit_for(self, model: str, max_tokens: int | None) -> int:
        """Return the output limit an agent turn on ``model`` sends.

        The limit is ``max_tokens`` when set, else the model's catalog maximum
        output, capped at half the compaction limit. The pre-request context
        check admits input up to the compaction limit minus this value, so the cap
        keeps that input budget positive and input plus output inside the context
        window, which OpenRouter and pre-4.5 Claude models enforce by rejecting
        the request.
        """
        requested = max_tokens if max_tokens is not None else model_max_output_tokens(model)
        _, policy_limit_tokens = self.compaction_limit_for(model)
        return min(requested, policy_limit_tokens // 2)

    @staticmethod
    def context_window_for(model: str) -> int:
        """Resolve a model window, failing toward the conservative local cap."""
        window = get_model_context_window(model)
        if window is None:
            window = UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS
            logger.warning(
                "Model context window is not registered; applying conservative history cap",
                event="conversation_memory.context_window_unknown",
                data={"model": model, "fallback_context_window": window},
            )
        return window
