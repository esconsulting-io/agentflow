"""Tests for the ``@prompt_block`` decorator's name-resolution contract."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_prompt_block_registry():
    """Snapshot + restore global registry so fixture blocks don't leak."""
    from framework.prompts.block_registry import prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    yield
    prompt_block_registry._blocks = snapshot


def test_decorator_registers_with_explicit_name():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(name="explicit_block", agents=["MainAgent"])
    async def render() -> str:
        return "hi"

    reg = prompt_block_registry.get_block("explicit_block")
    assert reg is not None
    assert reg.agents == ["MainAgent"]


def test_decorator_infers_name_from_function_when_missing():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(agents=["MainAgent"])
    async def inferred_block() -> str:
        return "hi"

    reg = prompt_block_registry.get_block("inferred_block")
    assert reg is not None
    assert reg.agents == ["MainAgent"]


def test_omitted_agents_target_every_agent_block_lookup():
    from framework.models.enums import ExecutionType
    from framework.prompts.agent_blocks import get_agent_blocks
    from framework.prompts.block_registry import prompt_block, prompt_block_registry, static_block
    from framework.prompts.metadata_overrides import prompt_block_targets_agent

    static_block("shared_static_block", "Shared static.", order=1)

    @prompt_block(name="shared_dynamic_block")
    async def render() -> str:
        return "Shared dynamic."

    static_reg = prompt_block_registry.get_block("shared_static_block")
    dynamic_reg = prompt_block_registry.get_block("shared_dynamic_block")

    assert static_reg is not None
    assert dynamic_reg is not None
    assert static_reg.agents == []
    assert dynamic_reg.agents == []
    assert prompt_block_targets_agent(static_reg, "MainAgent", None) is True
    assert prompt_block_targets_agent(dynamic_reg, "RecordsAgent", None) is True
    assert "shared_static_block" in get_agent_blocks("MainAgent", role=ExecutionType.AGENT)
    assert "shared_static_block" in get_agent_blocks("RecordsAgent", role=ExecutionType.SUB_AGENT)


def test_dynamic_prompt_block_rejects_roles_targeting():
    from framework.prompts.block_registry import PromptBlockRegistration

    async def _builder() -> str:
        return "content"

    with pytest.raises(ValueError, match="cannot declare roles targeting"):
        PromptBlockRegistration(name="role_targeted_dynamic_probe", roles=["sub_agent"], builder=_builder)


def test_role_targeted_prompt_block_requires_role():
    from framework.prompts.agent_targets import prompt_block_targets_runtime_agent
    from framework.prompts.block_registry import PromptBlockRegistration
    from framework.prompts.errors import PromptBlockContractError

    reg = PromptBlockRegistration(name="role_targeted_probe", roles=["sub_agent"])

    with pytest.raises(PromptBlockContractError, match="role is required"):
        prompt_block_targets_runtime_agent(reg, agent_name="PromptContextProbeAgent")


def test_decorator_rejects_empty_name():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(ValueError, match="non-empty string"):
        prompt_block(name="")

    with pytest.raises(ValueError, match="non-empty string"):
        prompt_block(name="   ")


def test_decorator_accepts_none_name_as_infer_from_function():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(name=None)  # type: ignore[arg-type]
    async def inferred_none_block() -> str:
        return "hi"

    assert prompt_block_registry.get_block("inferred_none_block") is not None


def test_decorator_rejects_padded_name():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(ValueError, match="cannot contain leading or trailing whitespace"):
        prompt_block(name="  padded_block  ", agents=None)


def test_decorator_rejects_sync_builder():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(TypeError, match="async function"):

        @prompt_block(name="sync_block")
        def render() -> str:
            return "not awaitable"


def test_duplicate_prompt_block_names_fail_loudly():
    from framework.prompts.block_registry import prompt_block

    @prompt_block(name="duplicate_block")
    async def first() -> str:
        return "first"

    with pytest.raises(ValueError, match="Duplicate prompt block registration"):

        @prompt_block(name="duplicate_block")
        async def second() -> str:
            return "second"


def test_duplicate_static_prompt_block_names_fail_loudly_when_content_differs():
    from framework.prompts.block_registry import static_block

    static_block("duplicate_static_block", "first", agents=["MainAgent"])

    with pytest.raises(ValueError, match="Duplicate prompt block registration"):
        static_block("duplicate_static_block", "second", agents=["MainAgent"])


def test_direct_import_falls_back_to_function_name():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(agents=["MainAgent"])
    async def direct_import_block() -> str:
        return "hi"

    assert prompt_block_registry.get_block("direct_import_block") is not None


def test_decorator_preserves_agent_cache_scope():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(name="shared_agent_cache_block", agents=["MainAgent"], agent_cache_scope="shared")
    async def render() -> str:
        return "hi"

    reg = prompt_block_registry.get_block("shared_agent_cache_block")
    assert reg is not None
    assert reg.agent_cache_scope == "shared"


def test_prompt_block_rejects_string_agents_form():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(ValueError, match="must be list"):

        @prompt_block(name="string_agents_block", agents="MainAgent")  # type: ignore[arg-type]
        async def render() -> str:
            return ""


def test_static_block_rejects_string_agents_form():
    from framework.prompts.block_registry import static_block

    with pytest.raises(ValueError, match="must be list"):
        static_block("string_static_block", "body", agents="MainAgent")  # type: ignore[arg-type]
