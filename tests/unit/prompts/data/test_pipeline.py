"""Unit tests for the prompt-data pipeline orchestrator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from framework.prompts.block_registry import (
    PromptBlockEmpty,
    SkipPromptBlockCache,
    prompt_block_name_context,
)
from framework.prompts.data import pipeline

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _ok(value: object) -> object:
    return value


async def _boom(message: str = "source failed") -> object:
    raise RuntimeError(message)


async def test_all_sources_succeed_renders_and_wraps() -> None:
    body = await pipeline(
        sources={"a": _ok(3), "b": _ok(7)},
        render="a={{ a }} b={{ b }}",
        block_name="demo",
    )
    assert body == "<demo>\na=3 b=7\n</demo>"


async def test_callable_render_receives_simple_namespace() -> None:
    captured: list[SimpleNamespace] = []

    def render_fn(data: SimpleNamespace) -> str:
        captured.append(data)
        return f"x={data.x}"

    body = await pipeline(
        sources={"x": _ok(42)},
        render=render_fn,
        block_name="demo",
    )
    assert body == "<demo>\nx=42\n</demo>"
    assert captured[0].x == 42


async def test_block_name_auto_detected_from_discovery_contextvar() -> None:
    with prompt_block_name_context("auto_block"):
        body = await pipeline(
            sources={"v": _ok(1)},
            render="value={{ v }}",
        )
    assert body == "<auto_block>\nvalue=1\n</auto_block>"


async def test_explicit_block_name_overrides_contextvar() -> None:
    with prompt_block_name_context("ignored"):
        body = await pipeline(
            sources={"v": _ok(1)},
            render="value={{ v }}",
            block_name="explicit",
        )
    assert body == "<explicit>\nvalue=1\n</explicit>"


async def test_wrap_false_returns_unwrapped_body() -> None:
    body = await pipeline(
        sources={"v": _ok(5)},
        render="value={{ v }}",
        wrap=False,
    )
    assert body == "value=5"


async def test_wrap_true_without_block_name_raises() -> None:
    with pytest.raises(ValueError, match="block_name"):
        await pipeline(
            sources={"v": _ok(5)},
            render="value={{ v }}",
        )


async def test_skip_when_predicate_raises_prompt_block_empty() -> None:
    with pytest.raises(PromptBlockEmpty):
        await pipeline(
            sources={"count": _ok(0)},
            skip_when=lambda d: d.count == 0,
            render="count: {{ count }}",
            block_name="demo",
        )


async def test_on_failure_raise_propagates_first_exception() -> None:
    with pytest.raises(RuntimeError, match="source failed"):
        await pipeline(
            sources={"ok": _ok(1), "bad": _boom()},
            render="x",
            on_failure="raise",
            block_name="demo",
        )


async def test_on_failure_raise_single_failure_propagates_directly() -> None:
    """One failure raises the bare exception (no ExceptionGroup wrapping)."""
    with pytest.raises(RuntimeError, match="boom"):
        await pipeline(
            sources={"a": _boom("boom")},
            render="{{ a }}",
            on_failure="raise",
            wrap=False,
        )


async def test_on_failure_raise_aggregates_multiple_failures() -> None:
    """Multiple failures surface together via :class:`BaseExceptionGroup`."""

    async def boom_b() -> object:
        raise ValueError("b")

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await pipeline(
            sources={"a": _boom("a"), "b": boom_b()},
            render="{{ a }} {{ b }}",
            on_failure="raise",
            wrap=False,
        )
    assert len(exc_info.value.exceptions) == 2
    types = {type(e) for e in exc_info.value.exceptions}
    assert types == {RuntimeError, ValueError}


async def test_on_failure_raise_aggregates_baseexception_members() -> None:
    """Aggregate path accepts BaseException-based members (e.g., PromptBlockEmpty)."""
    from framework.prompts.block_registry import PromptBlockEmpty

    async def boom_a() -> object:
        raise RuntimeError("a")

    async def boom_b() -> object:
        raise PromptBlockEmpty()

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await pipeline(
            sources={"a": boom_a(), "b": boom_b()},
            render="{{ a }} {{ b }}",
            on_failure="raise",
            wrap=False,
        )
    assert len(exc_info.value.exceptions) == 2


async def test_on_failure_skip_raises_prompt_block_empty() -> None:
    with pytest.raises(PromptBlockEmpty):
        await pipeline(
            sources={"ok": _ok(1), "bad": _boom()},
            render="x",
            on_failure="skip",
            block_name="demo",
        )


async def test_on_failure_degrade_raises_skip_cache_with_partial_body() -> None:
    """Degrade path renders a body with failed sources replaced by ``None``."""
    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await pipeline(
            sources={"a": _ok(4), "b": _boom()},
            render="a={{ a }} b={{ b }}",
            block_name="demo",
        )
    assert exc_info.value.content == "<demo>\na=4 b=None\n</demo>"
    assert "dependency failure" in (exc_info.value.reason or "")


async def test_degrade_path_wraps_body_when_wrap_is_true() -> None:
    """on_failure=degrade with wrap=True wraps SkipPromptBlockCache.content for symmetry with success path."""
    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await pipeline(
            sources={"a": _ok(4), "b": _boom()},
            render="a={{ a }} b={{ b }}",
            on_failure="degrade",
            wrap=True,
            block_name="demo",
        )
    assert exc_info.value.content == "<demo>\na=4 b=None\n</demo>"


async def test_degrade_path_does_not_wrap_when_wrap_is_false() -> None:
    """wrap=False is honored on the degrade path too."""
    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await pipeline(
            sources={"a": _ok(4), "b": _boom()},
            render="a={{ a }} b={{ b }}",
            on_failure="degrade",
            wrap=False,
        )
    assert exc_info.value.content == "a=4 b=None"


async def test_skip_when_with_failure_raises_skip_cache_with_empty_body() -> None:
    """A degraded build that also satisfies skip_when caches nothing this turn."""
    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await pipeline(
            sources={"count": _boom()},
            skip_when=lambda d: not d.count,
            render="count: {{ count }}",
            block_name="demo",
        )
    assert exc_info.value.content == ""


async def test_pipeline_runs_sources_in_parallel() -> None:
    """All sources start before any of them complete."""
    started = asyncio.Event()
    can_finish = asyncio.Event()

    async def slow() -> int:
        started.set()
        await can_finish.wait()
        return 1

    async def trigger() -> int:
        await started.wait()
        can_finish.set()
        return 2

    body = await pipeline(
        sources={"slow": slow(), "trigger": trigger()},
        render="{{ slow }}+{{ trigger }}",
        block_name="demo",
    )
    assert body == "<demo>\n1+2\n</demo>"


async def test_jinja_conditional_template_renders() -> None:
    body = await pipeline(
        sources={"a": _ok(2), "b": _ok(0)},
        render="""\
a: {{ a }}
{%- if b %}
b: {{ b }}
{%- endif %}""",
        block_name="demo",
    )
    assert body == "<demo>\na: 2\n</demo>"
