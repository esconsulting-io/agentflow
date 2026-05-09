"""Source primitives for the prompt-data pipeline.

A ``Source`` is anything that produces a single value when awaited —
typically a coroutine returned by ``gql(...)`` or ``compute(...)``. The
pipeline calls ``asyncio.gather(*sources.values())`` so duck-typing is
enough; an explicit ``Protocol`` would only repeat what
``Awaitable[Any]`` already says.
"""

from collections.abc import Awaitable
from typing import Any

from framework.prompts.data.sources.compute import compute
from framework.prompts.data.sources.graphql import gql

Source = Awaitable[Any]

__all__ = ["Source", "compute", "gql"]
