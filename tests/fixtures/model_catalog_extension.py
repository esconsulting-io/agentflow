"""Minimal extension-owned model policy used by control-catalog migration tests."""

from framework.extensions import AgentFlowExtension, register_extension_platform_model_policy
from framework.llm.model_registry import ModelSpec

EXTENSION_MODEL_ID = "openai/extension-owned-model-v1"
EXTENSION_ID = "test-control-catalog"
EXTENSION_MODULE = __name__
EXTENSION_MODEL_SPEC = ModelSpec(
    "Extension-owned OpenAI model",
    128_000,
    "openai",
    cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": None, "cache_write": None},
    max_tokens=8_192,
    supports_tools=True,
    released_at="2026-09-01",
)


def register() -> None:
    register_extension_platform_model_policy(
        EXTENSION_ID,
        model_specs={EXTENSION_MODEL_ID: EXTENSION_MODEL_SPEC},
        platform_model_replacements={},
    )


extension = AgentFlowExtension(
    id=EXTENSION_ID,
    version="1.0.0",
    register=register,
)
