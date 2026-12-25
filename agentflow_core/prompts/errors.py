"""Exceptions raised by prompt validation and prompt block rendering."""

from agentflow_core.utils.prompt_errors import PromptBlockContractError


class SkipPromptBlockCache(BaseException):
    """Control-flow signal: render this body but do NOT cache it.

    Inherits from :class:`BaseException` so well-meaning ``except Exception:``
    clauses in block builders cannot accidentally swallow the signal. Mirrors
    Python's own control-flow exceptions (:class:`KeyboardInterrupt`,
    :class:`SystemExit`, :class:`GeneratorExit`, :class:`StopIteration`).

    Builders should raise this only for narrow, recognized transient states
    where rendering can degrade gracefully but writing that degraded result
    to the TTL cache would make future healthy requests stale.
    """

    def __init__(self, content: str | None = None, *, reason: str | None = None) -> None:
        super().__init__(reason or "prompt block result should not be cached")
        self.content = content
        self.reason = reason


class PromptBlockEmpty(BaseException):
    """Control-flow signal: omit this block from the rendered prompt.

    Inherits from :class:`BaseException` so block builders that wrap their
    work in ``except Exception:`` cannot accidentally swallow the signal.

    For cacheable blocks, an empty entry is still written to the per-block
    cache so subsequent requests short-circuit without re-running the builder.
    """


__all__ = ["PromptBlockContractError", "PromptBlockEmpty", "SkipPromptBlockCache"]
