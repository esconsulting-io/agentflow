"""Move saved model choices off the deprecated Gemini 2.5 Pro and Gemini 2.5 Flash routes.

Google deprecated ``gemini-2.5-pro`` and ``gemini-2.5-flash``: neither is selectable in Google AI Studio, and from
2026-12-01 Google routes every API request for them to its replacement, billed at that model's rates
(https://aistudio.google.com/docs/pricing, https://aistudio.google.com/docs/deprecations). The code catalog no longer
carries ``gemini/gemini-2.5-pro`` or ``gemini/gemini-2.5-flash``. Agent hydration rejects a ``llm_config.model`` or
``reflection_model`` that is not a catalog id, and a tool whose locked model does not validate is removed from its
agents, so every saved choice that a run dispatches is moved to the model Google routes it to:

- Gemini 2.5 Pro -> ``gemini/gemini-3.8-flash``;
- Gemini 2.5 Flash -> ``gemini/gemini-3.5-flash-lite``.

Choices moved:

- ``agents.llm_config.model`` and ``agents.reflection_model`` (agents and sub-agents);
- ``tenant_config.default_model``, ``tenant_config.default_reflection_model`` and every
  ``tenant_config.llm_helper_models`` value;
- ``guardrails.model`` and ``agent_guardrails.model``;
- every workspace argument lock (``tools.configuration.locked_arguments``) holding a retired id;
- in Agent Lab sessions (``conversations.extra_metadata.agent_lab``): each ``candidates[*].runtime_defaults`` and
  ``candidates[*].runtime_overrides``, ``source_seed.source_runtime_defaults`` and
  ``evaluation_source.runtime_overrides``.

A moved ``llm_config`` or Lab runtime object drops the settings its replacement does not accept: every sampling
parameter (neither replacement takes ``temperature``, ``top_p``, ``frequency_penalty`` or ``presence_penalty``), a
reasoning token budget, a disabled reasoning choice (both replacements reason on every request), and an effort outside
the replacement's supported efforts. A dropped reasoning choice leaves the run on its model's default effort.

Each replacement is added to ``tenant_config.llm_enabled_models`` when that list held one of the ids it replaces or a
choice moved to it, and to a non-deleted Google ``llm_configurations.allowed_models`` list that held one of the ids
it replaces. Saved selections (``tenant_config.llm_enabled_models``, ``llm_configurations.allowed_models``,
``guardrails.allowed_models`` and ``agent_guardrails.allowed_models``) then drop the deprecated ids, and the
``llm_enabled_models`` column default drops them.

History is left as recorded: usage events and summaries, execution metrics, evaluation runs and attempts, Agent Lab
message responses, Lab evaluation judge settings and recommendation proposals, and conversation parts keep the model
id they ran on.

``backward_compatible = True``: every value written here is a catalog id of the previous release.

Revision ID: 0351_retire_gemini_2_5_models
Revises: 0350_retire_claude_4_direct_models
Create Date: 2026-11-17
"""

from __future__ import annotations

from migrations.model_retirement import ModelRetirement, retire_models, set_enabled_models_default

revision = "0351_retire_gemini_2_5_models"
down_revision = "0350_retire_claude_4_direct_models"
branch_labels = None
depends_on = None
backward_compatible = True

_PRO_REPLACEMENT = "gemini/gemini-3.8-flash"
_FLASH_REPLACEMENT = "gemini/gemini-3.5-flash-lite"
RETIREMENT = ModelRetirement(
    replacements={
        "gemini/gemini-2.5-pro": _PRO_REPLACEMENT,
        "gemini/gemini-2.5-flash": _FLASH_REPLACEMENT,
    },
    accepted_reasoning_modes={
        _PRO_REPLACEMENT: ("omitted", "enabled"),
        _FLASH_REPLACEMENT: ("omitted", "enabled"),
    },
    supported_efforts={
        _PRO_REPLACEMENT: ("low", "medium", "high"),
        _FLASH_REPLACEMENT: ("minimal", "low", "medium", "high"),
    },
    provider="google",
)

_PREVIOUS_ENABLED_MODELS_DEFAULT = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano",
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
    "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
    "xai/grok-3",
    "xai/grok-3-mini",
    "xai/grok-4",
    "xai/grok-4.3",
    "xai/grok-4.20",
    "xai/grok-4.20-0309-reasoning",
    "xai/grok-4.20-non-reasoning",
    "xai/grok-4.20-0309-non-reasoning",
    "xai/grok-4.20-multi-agent",
    "xai/grok-4.20-multi-agent-0309",
    "xai/grok-4-1-fast-reasoning",
    "xai/grok-4-1-fast-non-reasoning",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.5-flash",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-pro",
    "gemini/gemini-2.5-flash",
    "gemini/gemini-2.5-flash-lite",
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
)
_ENABLED_MODELS_DEFAULT = tuple(
    model_id for model_id in _PREVIOUS_ENABLED_MODELS_DEFAULT if model_id not in RETIREMENT.replacements
)


def upgrade() -> None:
    retire_models(RETIREMENT)
    set_enabled_models_default(_ENABLED_MODELS_DEFAULT)


def downgrade() -> None:
    # Moved choices and removed selections are not restored: the retired routes cannot be dispatched.
    set_enabled_models_default(_PREVIOUS_ENABLED_MODELS_DEFAULT)
