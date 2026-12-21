"""Move saved model choices off the end-of-life Amazon Bedrock Claude 3.5, 3.7 and Sonnet 4 routes.

Amazon Bedrock returns ``ResourceNotFoundException`` ("end of its life") for
``anthropic.claude-3-5-haiku-20241022-v1:0``,
``anthropic.claude-3-5-sonnet-20241022-v2:0``, ``anthropic.claude-3-7-sonnet-20250219-v1:0`` and
``anthropic.claude-sonnet-4-20250514-v1:0`` (direct and ``us.`` inference profiles, us-east-1 and us-west-2, checked
2026-11-28), and the code catalog no longer carries them. Agent hydration rejects a ``llm_config.model`` that is not a
catalog id, so every saved choice that a run dispatches moves to ``bedrock/anthropic.claude-sonnet-5-5``, the Bedrock
Claude route the catalog now carries. Its reasoning is mandatory, so a moved choice drops every sampling parameter, a
reasoning token budget, a disabled reasoning choice and an effort outside ``low``..``max``; a dropped reasoning choice
leaves the run on the model's default effort.

The replacement is added to ``tenant_config.llm_enabled_models`` when that list held a retired id or a choice moved to
it, and to a non-deleted Bedrock ``llm_configurations.allowed_models`` list that held a retired id. Saved selections
then drop the retired ids, and the ``llm_enabled_models`` column default replaces them with the replacement. History
keeps the model id each run used.

``backward_compatible = False``: the replacement is not a catalog id of the previous release, whose agent hydration
would reject a moved choice.

Revision ID: 0388_retire_bedrock_claude_eol_models
Revises: 0386_grant_podcast_artifact_from_retired_tool
Create Date: 2026-11-28
"""

from __future__ import annotations

from migrations.model_retirement import ModelRetirement, retire_models, set_enabled_models_default

revision = "0388_retire_bedrock_claude_eol_models"
down_revision = "0386_grant_podcast_artifact_from_retired_tool"
branch_labels = None
depends_on = None
backward_compatible = False

_REPLACEMENT = "bedrock/anthropic.claude-sonnet-5-5"
RETIREMENT = ModelRetirement(
    replacements={
        "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0": _REPLACEMENT,
        "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0": _REPLACEMENT,
        "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0": _REPLACEMENT,
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0": _REPLACEMENT,
    },
    accepted_reasoning_modes={_REPLACEMENT: ("omitted", "enabled")},
    supported_efforts={_REPLACEMENT: ("low", "medium", "high", "xhigh", "max")},
    provider="bedrock",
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
# The replacement takes the first retired id's place, so a tenant created with the default keeps a Bedrock Claude.
_ENABLED_MODELS_DEFAULT = tuple(
    dict.fromkeys(RETIREMENT.replacements.get(model_id, model_id) for model_id in _PREVIOUS_ENABLED_MODELS_DEFAULT)
)


def upgrade() -> None:
    retire_models(RETIREMENT)
    set_enabled_models_default(_ENABLED_MODELS_DEFAULT)


def downgrade() -> None:
    # Moved choices and removed selections are not restored: the retired routes cannot be dispatched.
    set_enabled_models_default(_PREVIOUS_ENABLED_MODELS_DEFAULT)
