"""Shared harness for the memory and wiki tool integration suites.

Every case runs on its own freshly provisioned, migrated and bootstrapped tenant database with real
PostgreSQL/pgvector, the real Redis budget admission pool, and the production settings, memory, wiki, dedup and
error-classification code, executed through ``Tool.run`` with an explicit ``ToolRuntimeContext``. Embeddings are the
only external service, replaced at its transport boundary: LiteLLM's OpenAI client sends its requests through
``litellm.aclient_session``, an ``httpx.AsyncClient`` backed by ``DeterministicEmbeddingProvider``, which answers with
a deterministic bag-of-words vector so restatements of one fact are near-identical and unrelated facts are not.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import re
from typing import Any

import httpx
import sqlalchemy as sa

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.memory.embedding import MEMORY_EMBEDDING_DIM
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.observability.usage_context import set_agent_name
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.serialization import safe_json_serialize
from tests.fixtures.principals import set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

TENANT_PREFIX = "processing-test-memory-wiki-"
PROVIDER_KEY = "sk-memorywikitest012"
UNPARTITIONED_WIKI = "wiki:unpartitioned:v1"
UUID_PATTERN = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class DeterministicEmbeddingProvider:
    """OpenAI-compatible embeddings endpoint serving deterministic bag-of-words vectors.

    One hashed axis per non-stopword plus a constant axis, so texts with the same content words (in any order, any
    repetition count) have cosine similarity 1.0, and texts with no content word in common score far below the
    0.25 recall floor. ``fail_with`` makes every request answer with that HTTP status instead.
    """

    STOPWORDS = frozenset({"a", "an", "the", "on", "our", "is", "of"})

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.fail_with: int | None = None

    @classmethod
    def vector(cls, text: str, dimensions: int = MEMORY_EMBEDDING_DIM) -> list[float]:
        values = [0.0] * dimensions
        values[0] = 0.1
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            if word not in cls.STOPWORDS:
                values[1 + int(hashlib.sha256(word.encode()).hexdigest(), 16) % (dimensions - 1)] += 1.0
        norm = math.sqrt(sum(value * value for value in values))
        return [value / norm for value in values]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "text-embedding-3-small"}, {"id": "text-embedding-3-large"}]}
            )
        body = json.loads(request.content)
        self.requests.append(body)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with, json={"error": {"message": "provider unavailable"}})
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        dimensions = body["dimensions"]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": body["model"],
                "data": [
                    {"object": "embedding", "index": index, "embedding": self.vector(text, dimensions)}
                    for index, text in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": 8 * len(inputs), "total_tokens": 8 * len(inputs)},
            },
        )


# The policy an agent with no configured memory policy resolves to.
_AGENT_DEFAULT_MEMORY_POLICY = MemoryPolicy()


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    other_user_id: str
    provider: DeterministicEmbeddingProvider

    async def run(
        self,
        tool: Any,
        arguments: dict[str, Any],
        *,
        agent_id: str | None = None,
        conversation_id: str | None = "conv-memory-wiki",
        user_id: str | None = None,
        ambient_user_id: str | None = None,
        memory_policy: MemoryPolicy = _AGENT_DEFAULT_MEMORY_POLICY,
        memory_enabled: bool = True,
        chat_search_enabled: bool = False,
        agent_approval_opt_out: bool = False,
        approval: ApprovalStatus | None = None,
        agent_name: str | None = None,
        auth_principal: AuthenticatedPrincipal | None = None,
    ) -> list[Event]:
        """Run ``tool`` through ``Tool.run`` as ``user_id`` (default: the tenant user).

        ``agent_name`` is the running agent the tool sees (team wiki access is per agent); ``auth_principal`` is the
        authenticated caller of the run (default: a person with the acting user id).

        ``ambient_user_id`` binds a different principal to the request ContextVars, to prove the tool acts for the
        runtime identity only. ``approval`` plays the user deciding an approval-gated call through the process
        ``ApprovalManager`` (the approval endpoint's path); such a call needs a real ``conversation_id`` (see
        ``create_conversation``) because its approval card is persisted. A gated call without ``approval`` fails.
        """
        acting_user = user_id or self.user_id
        async with tenant_context(self.name):
            set_full_context_fixture(
                bearer_token=None,
                tenant_id=self.name,
                user_id=ambient_user_id or acting_user,
                agent_id=agent_id,
                auth_principal=auth_principal,
            )
            set_agent_name(agent_name)
            try:
                runtime = build_tool_runtime_context(
                    call_id=RealTestDataFactory.create_unique_id("memory-wiki-call"),
                    tenant_id=self.name,
                    user_id=acting_user,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    request_context=RuntimeContext(
                        memory_enabled=memory_enabled,
                        chat_search_enabled=chat_search_enabled,
                        memory_policy=memory_policy,
                    ),
                )
                # Store/CAS cases may explicitly exercise the supported per-agent approval opt-out.
                # Default approval is proved separately through the real agent factory and executor.
                run_options = {"approval_config_override": None} if agent_approval_opt_out else {}
                events: list[Event] = []
                async for event in tool.get().run(arguments, runtime=runtime, **run_options):
                    events.append(event)
                    if event.type == EventType.APPROVAL_REQUIRED:
                        assert approval is not None, f"{tool.get().name} asked for approval; pass approval="
                        outcome = await get_approval_manager().respond_to_approval(
                            request_id=event.content["id"], status=approval, approver_id=acting_user
                        )
                        assert outcome == ApprovalDecisionOutcome.APPLIED
                return events
            finally:
                set_agent_name(None)
                clear_context()

    async def create_conversation(self, *, user_id: str | None = None) -> str:
        """Persist a conversation owned by ``user_id`` (default: the tenant user) and return its id."""
        owner = user_id or self.user_id
        async with tenant_context(self.name):
            set_full_context_fixture(bearer_token=None, tenant_id=self.name, user_id=owner)
            try:
                db = await get_database()
                main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
                assert main_agent is not None
                conversation = await ConversationService.create_conversation(
                    owner_user_id=owner, agent_id=main_agent.id, title="Wiki history"
                )
                return conversation.id
            finally:
                clear_context()

    async def sql(self, statement: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        async with tenant_context(self.name):
            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(sa.text(statement), params or {})
                rows = [dict(row) for row in result.mappings().all()] if result.returns_rows else []
                await session.commit()
                return rows

    async def seed_memory(
        self,
        content: str,
        *,
        kind: str = "archival",
        scope: str = "user",
        agent_id: str | None = None,
        owner: str | None = None,
        partition: str | None = None,
        updated_at: datetime | None = None,
    ) -> str:
        """Insert one active memory row; archival rows carry the provider's vector for the pinned model."""
        embedding = None
        if kind == "archival":
            embedding = "[" + ",".join(str(value) for value in DeterministicEmbeddingProvider.vector(content)) + "]"
        [row] = await self.sql(
            "INSERT INTO memories (owner_user_id, scope, agent_id, kind, content, scope_partition_key, "
            "content_embedding, content_embedding_model, created_at, updated_at) VALUES (:owner, :scope, :agent_id, "
            ":kind, :content, :partition, CAST(:embedding AS vector), :model, now(), COALESCE(:updated_at, now())) "
            "RETURNING id::text AS id",
            {
                "owner": owner or self.user_id,
                "scope": scope,
                "agent_id": agent_id,
                "kind": kind,
                "content": content,
                "partition": partition,
                "embedding": embedding,
                "model": DEFAULT_EMBEDDING_MODEL if embedding is not None else None,
                "updated_at": updated_at,
            },
        )
        return row["id"]

    async def memory_row(self, memory_id: str) -> dict[str, Any]:
        [row] = await self.sql(
            "SELECT id::text AS id, owner_user_id, scope, agent_id, kind, content FROM memories "
            "WHERE id = CAST(:id AS uuid)",
            {"id": memory_id},
        )
        return row

    async def seed_page(
        self,
        path: str,
        content: str,
        *,
        owner: str | None = None,
        partition: str = UNPARTITIONED_WIKI,
    ) -> dict[str, Any]:
        [row] = await self.sql(
            "INSERT INTO wiki_pages (owner_user_id, scope_partition_key, path, content, created_at, updated_at) "
            "VALUES (:owner, :partition, :path, :content, now() - interval '1 hour', now() - interval '1 hour') "
            "RETURNING path, content, created_at, updated_at",
            {"owner": owner or self.user_id, "partition": partition, "path": path, "content": content},
        )
        return row

    async def page(
        self, path: str, *, owner: str | None = None, partition: str = UNPARTITIONED_WIKI
    ) -> dict[str, Any] | None:
        rows = await self.sql(
            "SELECT path, content, md5(content) AS md5, created_at, updated_at FROM wiki_pages "
            "WHERE owner_user_id = :owner AND scope_partition_key = :partition AND path = :path",
            {"owner": owner or self.user_id, "partition": partition, "path": path},
        )
        return rows[0] if rows else None


def tool_result(events: list[Event]) -> Any:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == [], [safe_json_serialize(error) for error in errors]
    [end] = [event for event in events if event.type == EventType.END]
    result = safe_json_serialize(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def tool_error(events: list[Event]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return safe_json_serialize(error)


def error_summary(error: dict[str, Any]) -> tuple[str, str, bool]:
    return error["error_type"], error["error_message"], error["retryable"]
