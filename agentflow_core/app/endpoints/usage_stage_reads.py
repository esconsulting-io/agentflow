"""In-flight latency-stage reads that concurrent equal usage requests share (``usage._read_usage_latency_stages``)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from weakref import WeakKeyDictionary

from agentflow_core.database import PostgreSQLSessionPool


@dataclass
class UsageStageRead:
    task: asyncio.Task[dict[str, Any]]
    waiters: int = 0


class UsageStageReads:
    """Unfinished stage reads per database and window start, dropped when the database object is collected."""

    __slots__ = ("by_db",)

    def __init__(self) -> None:
        self.by_db: WeakKeyDictionary[PostgreSQLSessionPool, dict[datetime, UsageStageRead]] = WeakKeyDictionary()


stage_reads = UsageStageReads()
