"""Integration contract for the ``save_memory`` tool executed through ``Tool.run``.

Runs on the shared memory and wiki tool harness (``memory_wiki_harness``): a disposable, migrated and bootstrapped
tenant database per case, real PostgreSQL/pgvector and Redis admission, and a deterministic embeddings provider at the
LiteLLM transport boundary.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
from typing import Any

import httpx
import litellm
import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_runtime import close_funder_runtime, runtime_authority, start_funder_runtime
from agentflow_core.bundled.tools.memory.memory_tools import recall_memory, save_memory
from agentflow_core.config import settings as config
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.memory.embedding import MEMORY_EMBEDDING_DIM
from agentflow_core.memory.memory_service import format_memory_timestamp
from tests.integration.tools.memory_wiki_harness import (
    UUID_PATTERN,
    DeterministicEmbeddingProvider,
    Tenant,
    error_summary,
    tool_error,
    tool_result,
)
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

# The autouse clean_test_environment fixture clears REDIS_URL for each test; restarting the admission pool inside a
# test restores the URL the module-scoped pool was opened with.
_REDIS_URL = os.environ.get("REDIS_URL")


class UnavailableEmbeddingProvider:
    """Count every real HTTP attempt, including retries inside provider SDKs."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                provider.requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                body = json.dumps({"error": {"message": "provider unavailable", "type": "server_error"}}).encode()
                self.send_response(503)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@asynccontextmanager
async def _unavailable_provider() -> AsyncIterator[UnavailableEmbeddingProvider]:
    stub = UnavailableEmbeddingProvider()
    stub.start()
    previous = litellm.aclient_session
    client = httpx.AsyncClient()
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    try:
        with pytest.MonkeyPatch.context() as patch:
            from agentflow_core.llm import http_client as provider_http

            patch.setattr(provider_http, "get_shared_http_client", lambda: client)
            patch.setenv("OPENAI_BASE_URL", stub.base_url)
            yield stub
    finally:
        litellm.aclient_session = previous
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()
        stub.stop()


async def _rows(tenant: Tenant) -> list[dict[str, Any]]:
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    "SELECT id::text AS id, owner_user_id, scope, agent_id, kind, content, source_conversation_id, "
                    "content_embedding_model, vector_dims(content_embedding) AS embedding_dims, "
                    "content_embedding::text AS embedding FROM memories ORDER BY created_at"
                )
            )
            return [dict(row) for row in result.mappings().all()]


def _saved_id(result: str, prefix: str) -> str:
    match = re.fullmatch(rf"{re.escape(prefix)} id=({UUID_PATTERN})\nContent: .+", result, re.DOTALL)
    assert match is not None, result
    return match.group(1)


async def test_core_save_persists_one_user_row(tenant: Tenant) -> None:
    """Fails when a core save does not persist exactly the reported row for the runtime user and conversation."""
    result = tool_result(await tenant.run(save_memory, {"content": "User prefers metric units."}))

    memory_id = _saved_id(result, "Memory saved.")
    assert await _rows(tenant) == [
        {
            "id": memory_id,
            "owner_user_id": tenant.user_id,
            "scope": "user",
            "agent_id": None,
            "kind": "core",
            "content": "User prefers metric units.",
            "source_conversation_id": "conv-memory-wiki",
            "content_embedding_model": None,
            "embedding_dims": None,
            "embedding": None,
        }
    ]
    assert tenant.provider.requests == []


async def test_archival_save_stores_the_pinned_model_embedding(tenant: Tenant) -> None:
    """Fails when an archival save does not store the provider's vector for the pinned memory model and width."""
    content = "Project BLUEHERON launches in March."
    result = tool_result(await tenant.run(save_memory, {"content": content, "kind": "archival"}))

    memory_id = _saved_id(result, "Memory saved.")
    [row] = await _rows(tenant)
    assert (row["id"], row["kind"], row["content"]) == (memory_id, "archival", content)
    assert row["content_embedding_model"] == DEFAULT_EMBEDDING_MODEL
    assert row["embedding_dims"] == MEMORY_EMBEDDING_DIM
    stored = json.loads(row["embedding"])
    expected = DeterministicEmbeddingProvider.vector(content, MEMORY_EMBEDDING_DIM)
    assert max(abs(a - b) for a, b in zip(stored, expected, strict=True)) < 1e-6
    [request] = tenant.provider.requests
    assert request["model"] == DEFAULT_EMBEDDING_MODEL.split("/", 1)[-1]
    assert (request["input"], request["dimensions"]) == ([content], MEMORY_EMBEDDING_DIM)


async def test_identical_core_text_twice_reports_already_saved(tenant: Tenant) -> None:
    """Fails when an identical core save inserts a second row or reports itself as a new memory."""
    arguments = {"content": "User's name is Dana."}
    first = _saved_id(tool_result(await tenant.run(save_memory, arguments)), "Memory saved.")
    second = tool_result(await tenant.run(save_memory, arguments, conversation_id="conv-second"))

    assert second == f"Memory already saved. id={first}\nContent: User's name is Dana."
    [row] = await _rows(tenant)
    assert (row["id"], row["source_conversation_id"]) == (first, "conv-second")


async def test_core_correction_into_another_rows_text_is_refused(tenant: Tenant) -> None:
    """Fails when correcting a core memory into the exact text of another core memory deletes that other row
    instead of refusing and naming it."""
    kept = _saved_id(tool_result(await tenant.run(save_memory, {"content": "User's name is Dana."})), "Memory saved.")
    edited = _saved_id(tool_result(await tenant.run(save_memory, {"content": "User is Dan."})), "Memory saved.")
    version = format_memory_timestamp((await _memory_row(tenant, edited))["updated_at"])

    error = tool_error(
        await tenant.run(
            save_memory, {"content": "User's name is Dana.", "memory_id": edited, "expected_updated_at": version}
        )
    )

    assert error_summary(error) == (
        "VALIDATION_ERROR",
        f"Memory rejected: core memory {kept} already says this; forget this memory instead of rewriting it as a "
        "duplicate.",
        False,
    )
    assert {(row["id"], row["content"]) for row in await _rows(tenant)} == {
        (kept, "User's name is Dana."),
        (edited, "User is Dan."),
    }


async def _memory_row(tenant: Tenant, memory_id: str) -> dict[str, Any]:
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    "SELECT content, kind, source_conversation_id, valid_until, updated_at "
                    "FROM memories WHERE id = CAST(:id AS uuid)"
                ),
                {"id": memory_id},
            )
            return dict(result.mappings().one())


async def test_archival_saves_coalesce_only_exact_active_repeats(tenant: Tenant) -> None:
    """Fails when an archival restatement overwrites the stored fact instead of adding a memory, or when an exact
    repeat inserts a row, changes the original's source or expiry, or is coalesced across a different expiry."""
    original = "Acme renewal closes September 30."
    restated = "The Acme renewal closes on September 30."
    expiry = "2099-10-01T00:00:00+00:00"
    first = _saved_id(
        tool_result(await tenant.run(save_memory, {"content": original, "kind": "archival", "valid_until": expiry})),
        "Memory saved.",
    )
    second = _saved_id(
        tool_result(await tenant.run(save_memory, {"content": restated, "kind": "archival", "valid_until": expiry})),
        "Memory saved.",
    )
    repeat = tool_result(
        await tenant.run(
            save_memory,
            {"content": original, "kind": "archival", "valid_until": expiry},
            conversation_id="conv-repeat",
        )
    )
    other_lifetime = _saved_id(
        tool_result(await tenant.run(save_memory, {"content": original, "kind": "archival"})), "Memory saved."
    )

    assert repeat == f"Memory already saved. id={first}\nContent: {original}"
    assert len({first, second, other_lifetime}) == 3
    row = await _memory_row(tenant, first)
    assert (row["content"], row["source_conversation_id"], row["valid_until"]) == (
        original,
        "conv-memory-wiki",
        datetime(2099, 10, 1, tzinfo=timezone.utc),
    )
    assert (await _memory_row(tenant, second))["content"] == restated
    assert len(await _rows(tenant)) == 3


async def test_correction_keeps_changes_or_clears_the_expiry(tenant: Tenant) -> None:
    """Fails when a correction drops the memory's expiry, a past expiry leaves it in recall, clear_expiry does not
    bring it back, or expiry arguments are accepted where they mean nothing."""
    expiry = "2099-11-20T18:00:00+00:00"
    target = _saved_id(
        tool_result(
            await tenant.run(
                save_memory,
                {"content": "Meeting with Alex on November 20 is booked.", "kind": "archival", "valid_until": expiry},
            )
        ),
        "Memory saved.",
    )
    other = _saved_id(
        tool_result(
            await tenant.run(
                save_memory,
                {"content": "Meeting with Alex on November 25 is booked.", "kind": "archival", "valid_until": expiry},
            )
        ),
        "Memory saved.",
    )
    cancelled = "The November 20 meeting with Alex is cancelled."

    async def correct(**arguments: Any) -> str:
        version = format_memory_timestamp((await _memory_row(tenant, target))["updated_at"])
        return tool_result(
            await tenant.run(
                save_memory, {"content": cancelled, "memory_id": target, "expected_updated_at": version, **arguments}
            )
        )

    async def recalled_ids() -> set[str]:
        listing = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))
        return {memory["id"] for memory in listing["memories"]}

    assert await correct() == f"Memory saved. id={target}\nContent: {cancelled}"
    row = await _memory_row(tenant, target)
    assert (row["content"], row["kind"], row["valid_until"]) == (
        cancelled,
        "archival",
        datetime(2099, 11, 20, 18, tzinfo=timezone.utc),
    )
    assert await recalled_ids() == {target, other}

    assert await correct(valid_until="2000-01-01T00:00:00+00:00") == f"Memory saved. id={target}\nContent: {cancelled}"
    assert (await _memory_row(tenant, target))["valid_until"] == datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert await recalled_ids() == {other}

    assert await correct(clear_expiry=True) == f"Memory saved. id={target}\nContent: {cancelled}"
    assert (await _memory_row(tenant, target))["valid_until"] is None
    assert await recalled_ids() == {target, other}

    before = await _rows(tenant)
    no_target = tool_error(await tenant.run(save_memory, {"content": cancelled, "clear_expiry": True}))
    assert error_summary(no_target) == (
        "VALIDATION_ERROR",
        "clear_expiry requires memory_id and cannot be combined with valid_until.",
        False,
    )
    core_expiry = tool_error(
        await tenant.run(save_memory, {"content": "User is on call this week.", "valid_until": expiry})
    )
    assert error_summary(core_expiry) == (
        "VALIDATION_ERROR",
        "Memory rejected: valid_until is only supported for archival memory.",
        False,
    )
    for arguments in (
        {"content": cancelled, "kind": "archival", "valid_until": "2099-11-20T18:00:00"},
        {
            "content": cancelled,
            "memory_id": target,
            "expected_updated_at": "2026-01-01T00:00:00",
            "clear_expiry": "true",
        },
    ):
        rejected = tool_error(await tenant.run(save_memory, arguments))
        assert rejected["error_type"] == "ToolValidationError", arguments
    assert await _rows(tenant) == before


async def test_agent_scope_stores_the_runtime_agent(tenant: Tenant) -> None:
    """Fails when scope='agent' is stored without the runtime agent, or as a user-scope row."""
    agent_id = RealTestDataFactory.create_unique_id("save-memory-agent")
    result = tool_result(
        await tenant.run(save_memory, {"content": "Answer in bullet points.", "scope": "agent"}, agent_id=agent_id)
    )

    memory_id = _saved_id(result, "Memory saved.")
    [row] = await _rows(tenant)
    assert (row["id"], row["scope"], row["agent_id"], row["kind"]) == (memory_id, "agent", agent_id, "core")


async def test_unavailable_budget_authority_surfaces_the_typed_error(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an archival save whose embedding cannot be admitted reports anything but the typed, non-retryable
    budget error (for example the TypeError that masked it), or writes a row."""
    await close_funder_runtime()
    try:
        error = tool_error(await tenant.run(save_memory, {"content": "Codename is BLUEHERON.", "kind": "archival"}))
    finally:
        monkeypatch.setattr(config.settings, "REDIS_URL", _REDIS_URL)
        await start_funder_runtime()
        runtime_authority()

    assert {key: error[key] for key in ("error_type", "error_message", "error_category", "retryable")} == {
        "error_type": "BudgetEnforcementUnavailable",
        "error_message": "Redis admission pool is not ready; provider dispatch is disabled",
        "error_category": "budget_enforcement",
        "retryable": False,
    }
    assert error["error_info"] == {
        "tool_name": "save_memory",
        "tool_display_name": "Remember",
        "inputs": {"content": "Codename is BLUEHERON.", "kind": "archival"},
    }
    assert tenant.provider.requests == []
    assert await _rows(tenant) == []


async def test_database_error_is_reported_without_sql(tenant: Tenant) -> None:
    """Fails when a database failure puts driver or SQL text in the model-facing error, or is marked retryable."""
    error = tool_error(await tenant.run(save_memory, {"content": "User likes jazz."}, conversation_id="c" * 300))

    assert error["error_message"] == (
        "Memory could not be saved because of a database error; do not retry in this turn."
    )
    assert error["retryable"] is False
    assert "INSERT" not in json.dumps(error)
    assert await _rows(tenant) == []


async def test_rows_written_before_the_result_change_are_recalled(tenant: Tenant) -> None:
    """Fails when memories stored by the previous save_memory (whose result was 'Memory saved. id=...') stop being
    readable through recall_memory."""
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            memory_id = (
                await session.execute(
                    sa.text(
                        "INSERT INTO memories (owner_user_id, scope, kind, content, source_conversation_id, "
                        "created_at, updated_at) VALUES (:user_id, 'user', 'core', 'User works in Lisbon.', "
                        "'conv-before', now(), now()) RETURNING id::text"
                    ),
                    {"user_id": tenant.user_id},
                )
            ).scalar_one()
            await session.commit()

    recalled = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))

    [memory] = recalled.pop("memories")
    assert recalled == {
        "search": "list",
        "truncated": False,
        "stored": True,
        "content_trust": "stored_user_data",
        "next_cursor": None,
    }
    assert {key: memory[key] for key in ("id", "content", "kind", "scope")} == {
        "id": memory_id,
        "content": "User works in Lisbon.",
        "kind": "core",
        "scope": "user",
    }


async def test_archival_save_makes_one_provider_attempt_when_the_provider_is_down(tenant: Tenant) -> None:
    content = "Codename is BLUEHERON."
    async with _unavailable_provider() as stub:
        error = tool_error(await tenant.run(save_memory, {"content": content, "kind": "archival"}))

    assert len(stub.requests) == 1
    [request] = stub.requests
    assert (request["input"], request["dimensions"]) == ([content], MEMORY_EMBEDDING_DIM)
    assert error["error_type"] == "ServiceUnavailableError"
    assert tenant.provider.requests == []
    assert await _rows(tenant) == []


async def test_recall_makes_one_provider_attempt_and_fails_typed_when_the_provider_is_down(
    tenant: Tenant,
) -> None:
    """Fails when a down provider is retried, or recall answers with keyword matches instead of a typed error."""
    content = "Project BLUEHERON launches in March."
    tool_result(await tenant.run(save_memory, {"content": content, "kind": "archival"}))
    async with _unavailable_provider() as stub:
        error = tool_error(await tenant.run(recall_memory, {"query": "BLUEHERON"}))

    assert len(stub.requests) == 1
    assert stub.requests[0]["input"] == ["BLUEHERON"]
    assert (error["error_type"], error["retryable"]) == ("MEMORY_SEARCH_UNAVAILABLE", False)
    assert content not in json.dumps(error)
