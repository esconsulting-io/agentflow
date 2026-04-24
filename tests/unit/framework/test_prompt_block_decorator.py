"""Tests for the ``@prompt_block`` decorator's name-resolution contract.

``name=`` is required and explicit — no folder-inference magic, no
``fn.__name__`` fallback. This test module locks that contract down so
future refactors can't silently reintroduce name-by-convention behaviour.
"""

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

    @prompt_block(name="explicit_block", agent="MainAgent")
    async def render() -> str:
        return "hi"

    reg = prompt_block_registry.get_block("explicit_block")
    assert reg is not None
    assert reg.agents == ["MainAgent"]


def test_decorator_rejects_missing_name():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(TypeError):
        prompt_block()  # type: ignore[call-arg]


def test_decorator_rejects_empty_name():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(ValueError, match="non-empty string"):
        prompt_block(name="")

    with pytest.raises(ValueError, match="non-empty string"):
        prompt_block(name="   ")


def test_decorator_rejects_non_string_name():
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(ValueError, match="non-empty string"):
        prompt_block(name=None)  # type: ignore[arg-type]


def test_name_is_trimmed():
    from framework.prompts.block_registry import prompt_block, prompt_block_registry

    @prompt_block(name="  padded_block  ", agent=None)
    async def render() -> str:
        return ""

    assert prompt_block_registry.get_block("padded_block") is not None
    assert prompt_block_registry.get_block("  padded_block  ") is None


def test_direct_import_requires_explicit_name():
    """Regression guard: a PROMPT.py imported outside the discovery flow used
    to silently register under ``fn.__name__`` (typically ``"render"``),
    collapsing every such folder into a single colliding name. With explicit
    ``name=`` required, that pathway fails loudly at decorator call time.
    """
    from framework.prompts.block_registry import prompt_block

    with pytest.raises(TypeError):
        prompt_block(agent="MainAgent")  # type: ignore[call-arg]
