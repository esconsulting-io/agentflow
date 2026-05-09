"""Pipeline orchestrator for fetch+render dynamic prompt blocks.

``pipeline()`` collapses the fetch-extract-skip-render-wrap-cache-on-degrade
pattern into a single declarative call. Block authors describe *what to fetch*
and *how to render* — the pipeline runs sources in parallel, applies skip
predicates, renders, wraps with the block's XML tag, and signals
``SkipPromptBlockCache`` on partial failure so degraded output is returned
without polluting the per-block TTL cache.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Literal

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import (
    PromptBlockEmpty,
    SkipPromptBlockCache,
    _current_prompt_block_name,
    wrap_prompt_block,
)
from framework.prompts.data.render import render_body
from framework.prompts.data.sources import Source

logger = get_logger()

OnFailure = Literal["degrade", "raise", "skip"]


async def pipeline(
    sources: dict[str, Source],
    *,
    skip_when: Callable[[SimpleNamespace], bool] | None = None,
    render: str | Callable[[SimpleNamespace], str],
    on_failure: OnFailure = "degrade",
    wrap: bool = True,
    block_name: str | None = None,
) -> str:
    """Run sources in parallel, render, wrap, and cache-skip on partial failure.

    Args:
        sources: Named awaitables. Each name becomes an attribute on the
            ``data`` namespace passed to ``skip_when`` and ``render``.
        skip_when: Predicate over the fetched data. Returning ``True`` raises
            :class:`PromptBlockEmpty` so the block is omitted from the prompt.
        render: A Jinja2 template string (``{{ name }}``, ``{% if %}``) or a
            callable receiving the data namespace and returning the body.
        on_failure: How to handle source exceptions:
            ``"degrade"`` (default) replaces failed values with ``None``,
                renders, and raises ``SkipPromptBlockCache`` so the body is
                used this turn but not cached.
            ``"raise"`` propagates the first exception.
            ``"skip"`` returns ``""`` (block omitted entirely).
        wrap: When True, wrap the rendered body with ``<{block_name}>...</{block_name}>``.
        block_name: Override the auto-detected block name. Required when
            ``wrap=True`` and the pipeline is called outside a registered
            ``@prompt_block`` builder (e.g. from a test harness).

    Returns:
        The rendered, wrapped block body.

    Raises:
        PromptBlockEmpty: When ``skip_when`` returns True or ``on_failure="skip"``
            and any source raised.
        SkipPromptBlockCache: When ``on_failure="degrade"`` and one or more
            sources raised — the body is returned via ``.content`` for the
            current turn but not written to the cache.
    """
    results = await asyncio.gather(*sources.values(), return_exceptions=True)
    paired = dict(zip(sources.keys(), results, strict=True))
    failures: dict[str, BaseException] = {
        name: result for name, result in paired.items() if isinstance(result, BaseException)
    }

    if failures and on_failure == "raise":
        if len(failures) == 1:
            raise next(iter(failures.values()))
        raise BaseExceptionGroup(
            f"prompt pipeline: {len(failures)} sources failed",
            list(failures.values()),
        )

    if failures and on_failure == "skip":
        for name, exc in failures.items():
            logger.warning(f"prompt pipeline source {name!r} failed; skipping block: {exc}")
        raise PromptBlockEmpty()

    data = SimpleNamespace(
        **{name: (None if isinstance(result, BaseException) else result) for name, result in paired.items()}
    )

    for name, exc in failures.items():
        logger.warning(f"prompt pipeline source {name!r} failed; degrading: {exc}")

    if skip_when is not None and skip_when(data):
        if failures:
            raise SkipPromptBlockCache("", reason="prompt pipeline dependency failure")
        raise PromptBlockEmpty()

    body = render_body(render, data)

    if wrap:
        resolved_name = block_name or _current_prompt_block_name.get()
        if not resolved_name:
            raise ValueError(
                "pipeline(wrap=True) needs a block name. Pass block_name=... when "
                "calling outside a registered @prompt_block builder."
            )
        body = wrap_prompt_block(resolved_name, body)

    if failures:
        raise SkipPromptBlockCache(body, reason="prompt pipeline dependency failure")

    return body


__all__ = ["pipeline", "OnFailure"]
