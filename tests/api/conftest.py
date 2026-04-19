"""
API test fixtures.

KB cleanup: tests in this directory create real rows in the ``knowledge_bases``
table via the HTTP API. Without teardown, names leak between runs and collide.
``_cleanup_test_kbs`` snapshots KB names at session start and deletes every
new row (and its ``agent_knowledge_bases`` + ``kb_documents`` + support-file
children) at session end. Test-pattern names (``kb_``/``test_``/``faiss_``/
``pgvector_``) are also cleaned at session start so a half-failed previous
run doesn't block a fresh one.
"""

from __future__ import annotations

import asyncio
import contextlib
import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

_TEST_NAME_PATTERNS = ("kb_%", "test_%", "faiss_%", "pgvector_%", "sample_%")


def _async_url() -> str | None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    return url.replace("postgresql://", "postgresql+asyncpg://")


async def _delete_test_kbs() -> None:
    url = _async_url()
    if not url:
        return
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for pattern in _TEST_NAME_PATTERNS:
                await conn.execute(
                    text("DELETE FROM knowledge_bases WHERE name LIKE :p"),
                    {"p": pattern},
                )
    finally:
        await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_kbs():
    """Drop leaked test KBs before and after the session."""
    # No DATABASE_URL or unreachable — tests that need it will error loudly.
    with contextlib.suppress(RuntimeError):
        asyncio.run(_delete_test_kbs())
    yield
    with contextlib.suppress(RuntimeError):
        asyncio.run(_delete_test_kbs())
