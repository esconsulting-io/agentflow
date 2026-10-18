from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock
from uuid import uuid4
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import (
    chat_preparation as chat_preparation_endpoints,
    execution as execution_endpoints,
    knowledge_base_scope as knowledge_base_scope_endpoints,
)
from app.endpoints.knowledge_bases import (
    availability as availability_endpoints,
    create_from_files as create_from_files_endpoints,
    delete as delete_endpoints,
    list_get as list_get_endpoints,
    scope_context as knowledge_base_scope_context,
)
from app.middleware import auth0_middleware
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.knowledge import kb_registry
from framework.knowledge.base import Document as KBDocument
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.vectordb.pgvector_db import PGVectorDB
from framework.models.memory_policy import MemoryPolicy
from framework.plugins import ScopeRef
from framework.services.scoped_config_effective_service import ScopedConfigEffectiveService
from framework.services.scoped_config_override_service import ScopedConfigOverrideService
from framework.services.scoped_resource_binding_service import ScopedResourceBinding, ScopedResourceBindingService
from framework.utils import request_dedup as request_dedup_module
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.settings import user_settings_fixture

pytestmark = [
    pytest.mark.api,
    pytest.mark.asyncio,
    pytest.mark.filterwarnings(
        "ignore:datetime.datetime.utcnow\\(\\) is deprecated and scheduled for removal in a future version.*:"
        "DeprecationWarning"
    ),
]


@dataclass(slots=True)
class FakeKnowledgeBaseRecord:
    id: str
    name: str
    is_public: bool
    is_active: bool = True
    available: bool = True
    description: str = "Test KB"
    config: dict[str, Any] = field(default_factory=lambda: {"source_type": "file", "vector_db_type": "pgvector"})
    created_by_user_id: str = canonical_test_user_id("auth0|kb-test-user")
    created_at: datetime = field(default_factory=lambda: datetime(2025, 1, 1, tzinfo=timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime(2025, 1, 2, tzinfo=timezone.utc))
    enrichment_completed_at: datetime | None = field(default_factory=lambda: datetime(2025, 1, 3, tzinfo=timezone.utc))
    chunk_count: int = 3
    document_count: int = 1
    owner_provider: str | None = None
    owner_scope_type: str | None = None
    owner_scope_id: str | None = None


class FakeQueryResult:
    def __init__(
        self,
        *,
        records: list[FakeKnowledgeBaseRecord] | None = None,
        rows: list[tuple[str, str]] | None = None,
        mapping_rows: list[dict[str, Any]] | None = None,
    ):
        self._records = records or []
        self._rows = rows or []
        self._mapping_rows = mapping_rows

    def scalars(self) -> FakeQueryResult:
        return self

    def mappings(self) -> FakeQueryResult:
        return self

    def all(self) -> list[Any]:
        if self._mapping_rows is not None:
            return list(self._mapping_rows)
        if self._records:
            return list(self._records)
        return list(self._rows)

    def scalar_one_or_none(self) -> Any | None:
        if len(self._records) > 1:
            raise AssertionError(f"Expected at most one fake record, got {len(self._records)}")
        return self._records[0] if self._records else None


class FakeSession:
    def __init__(
        self,
        *,
        records: list[FakeKnowledgeBaseRecord],
        agent_rows: list[tuple[str, str]],
        bound_kb_ids: set[str] | None = None,
    ) -> None:
        self._records = records
        self._agent_rows = agent_rows
        self._bound_kb_ids = bound_kb_ids or set()
        self.statements: list[str] = []
        self.params: list[dict[str, Any] | None] = []

    async def execute(self, statement, params: dict[str, Any] | None = None) -> FakeQueryResult:
        compiled_params: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            compiled_params = dict(statement.compile().params)

        statement_text = str(statement)
        statement_lower = statement_text.lower()
        self.statements.append(statement_text)
        self.params.append(params)

        if "agent_knowledge_bases" in statement_lower:
            requested_ids = {str(kb_id) for kb_id in (params or {}).get("kb_ids", [])}
            rows = [row for row in self._agent_rows if row[0] in requested_ids]
            return FakeQueryResult(rows=rows)

        if "from knowledge_bases k" in statement_lower:
            records = list(self._records)
            if "k.available = true" in statement_lower:
                records = [record for record in records if record.available]
            if params and params.get("user_id"):
                current_user_id = str(params["user_id"])
                records = [
                    record for record in records if record.is_public or record.created_by_user_id == current_user_id
                ]
            if params and params.get("search"):
                needle = str(params["search"]).strip("%").lower()
                records = [
                    record
                    for record in records
                    if needle in record.name.lower() or needle in record.description.lower()
                ]
            if params and "scoped_kb_ids" in params:
                scoped_kb_ids = {str(kb_id) for kb_id in params["scoped_kb_ids"]}
                path_bound_kb_ids = {str(kb_id) for kb_id in params.get("path_bound_kb_ids", [])}
                records = [
                    record for record in records if record.id in scoped_kb_ids or record.id not in path_bound_kb_ids
                ]
            if "k.owner_provider is null" in statement_lower:
                records = [
                    record
                    for record in records
                    if record.owner_provider is None
                    and record.owner_scope_type is None
                    and record.owner_scope_id is None
                ]
            if params and "owner_scope_keys" in params:
                owner_scope_keys = {str(value) for value in params["owner_scope_keys"]}
                records = [
                    record
                    for record in records
                    if "\x1f".join(
                        (record.owner_provider or "", record.owner_scope_type or "", record.owner_scope_id or "")
                    )
                    in owner_scope_keys
                ]
            if params:
                offset = int(params.get("offset") or 0)
                limit = int(params.get("limit") or len(records))
                records = records[offset : offset + limit]
            return FakeQueryResult(
                mapping_rows=[
                    {
                        "id": record.id,
                        "name": record.name,
                        "description": record.description,
                        "config": record.config,
                        "is_public": record.is_public,
                        "created_by_user_id": record.created_by_user_id,
                        "created_at": record.created_at,
                        "updated_at": record.updated_at,
                        "enrichment_completed_at": record.enrichment_completed_at,
                        "available": record.available,
                        "chunk_count": record.chunk_count,
                        "document_count": record.document_count,
                    }
                    for record in records
                ]
            )

        if "from knowledge_bases" in statement_lower:
            records = [record for record in self._records if record.is_active]
            if "id_1" in compiled_params:
                records = [record for record in records if record.id == str(compiled_params["id_1"])]
            if "name_1" in compiled_params:
                records = [record for record in records if record.name == str(compiled_params["name_1"])]
            return FakeQueryResult(records=records)

        return FakeQueryResult(records=list(self._records))


class FakeSessionContext:
    def __init__(self, session: FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> FakeSession:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeDatabase:
    def __init__(
        self,
        *,
        records: list[FakeKnowledgeBaseRecord],
        agent_rows: list[tuple[str, str]],
        bound_kb_ids: set[str] | None = None,
    ) -> None:
        self._agent_rows = agent_rows
        self.session = FakeSession(records=records, agent_rows=agent_rows, bound_kb_ids=bound_kb_ids)

    def async_session_factory(self) -> FakeSessionContext:
        return FakeSessionContext(self.session)

    async def get_agent_names_by_kb(self, kb_ids: list[str]) -> dict[str, list[str]]:
        """Mirror ``PostgreSQLDatabase.get_agent_names_by_kb``: every input id
        keyed in the result, names sorted within each kb."""
        mapping: dict[str, list[str]] = {kb_id: [] for kb_id in kb_ids}
        wanted = set(kb_ids)
        for kb_id, agent_name in self._agent_rows:
            if kb_id in wanted:
                mapping[kb_id].append(agent_name)
        for kb_id in mapping:
            mapping[kb_id].sort()
        return mapping


class FakePgVectorDB:
    def __init__(
        self,
        *,
        listing_documents: list[dict[str, Any]],
        doc_map_documents: list[KBDocument],
    ) -> None:
        self._listing_documents = listing_documents
        self.doc_map = {doc.id: doc for doc in doc_map_documents}

    async def list_documents(self) -> list[dict[str, Any]]:
        return list(self._listing_documents)


class FakeSearchOnlyVectorDB:
    pass


class FakeBrowseConnection:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(self, statement: str, *params: Any) -> int:
        self.statements.append((statement, params))
        return len(self._authorized_rows(params))

    async def fetch(self, statement: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((statement, params))
        rows = self._authorized_rows(params)
        return rows[int(params[-1]) : int(params[-1]) + int(params[-2])]

    def _authorized_rows(self, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        denied = next((set(value) for value in params if isinstance(value, list)), set())
        if not denied:
            return list(self.rows)
        return [
            row
            for row in self.rows
            if not denied.intersection(
                {
                    str(row.get("document_id") or ""),
                    str(row.get("source_file") or ""),
                    str(row.get("chunk_metadata", {}).get("document_id") or ""),
                    str(row.get("chunk_metadata", {}).get("source_file") or ""),
                    str(row.get("chunk_metadata", {}).get("filename") or ""),
                }
            )
        ]


class FakeBrowseAcquire:
    def __init__(self, connection: FakeBrowseConnection) -> None:
        self.connection = connection

    async def __aenter__(self) -> FakeBrowseConnection:
        return self.connection

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeBrowsePool:
    def __init__(self, connection: FakeBrowseConnection) -> None:
        self.connection = connection

    def acquire(self) -> FakeBrowseAcquire:
        return FakeBrowseAcquire(self.connection)


def _browse_pgvector_db(*, table_name: str, kb_id: str, rows: list[dict[str, Any]]) -> PGVectorDB:
    """Real PGVectorDB over a canned pool so browse tests exercise the real SQL."""
    vdb = PGVectorDB(dsn="postgresql://test-host/test-db", table_name=table_name, kb_id=kb_id)
    vdb.connection = FakeBrowseConnection(rows)  # type: ignore[attr-defined]
    vdb._pool = FakeBrowsePool(vdb.connection)  # type: ignore[assignment]
    vdb._ensure_pool = AsyncMock()  # type: ignore[method-assign]
    vdb._bootstrap = AsyncMock(side_effect=AssertionError("content reads must not bootstrap schema"))  # type: ignore[method-assign]
    return vdb


class FakeChatAgent:
    name = "ChatKBTestAgent"
    config = SimpleNamespace(memory_policy=MemoryPolicy())
    _db_agent_id = "agent-db-id"

    def __init__(self) -> None:
        self.run_calls = 0

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
        return set()

    def run(self, **_kwargs):
        self.run_calls += 1

        async def _empty_generator():
            if False:
                yield None

        return _empty_generator()


class FakeChatDatabase:
    def __init__(self, assigned_kb_ids: list[str]) -> None:
        self.assigned_kb_ids = assigned_kb_ids

    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        assert agent_id == "agent-db-id"
        return list(self.assigned_kb_ids)


def _build_test_kb(
    *,
    kb_id: str,
    name: str,
    description: str,
    is_public: bool,
    vector_db_type: str,
    source_paths: list[str],
    vector_db: Any,
    stats: dict[str, Any],
    search_documents: list[KBDocument] | None = None,
) -> KnowledgeBase:
    kb = KnowledgeBase(
        name=name,
        description=description,
        source_paths=source_paths,
        source_type="file",
        vector_db_type=vector_db_type,
        is_public=is_public,
        created_by_user_id=canonical_test_user_id("auth0|kb-test-user"),
        tenant="test-tenant",
    )
    kb._id = kb_id
    kb._vector_db = vector_db
    kb._initialized = False
    kb.initialize_calls = 0
    kb.search_calls = 0

    async def _initialize(*, load_source: bool = True) -> None:  # noqa: ARG001 — match real signature
        kb.initialize_calls += 1
        kb._initialized = True

    async def _get_stats() -> dict[str, Any]:
        return dict(stats)

    def _to_dict() -> dict[str, Any]:
        return {
            "name": kb.name,
            "description": kb.description,
            "vector_db_type": kb.vector_db_type,
            "source_type": kb.source_type,
            "chunk_size": kb.chunk_size,
            "overlap_percentage": kb.overlap_percentage,
            "capabilities": {
                "search_types": ["semantic", "keyword", "hybrid"],
            },
            "multi_vector": {
                "enabled": False,
                "fields": [],
                "default_title_alpha": 0.1,
                "default_field_alphas": {},
            },
            "defaults": {"legacy": True},
        }

    async def _search(*, query: str, params: Any) -> list[KBDocument]:  # noqa: ARG001
        kb.search_calls += 1
        return list(search_documents or [])

    kb.initialize = _initialize  # type: ignore[method-assign]
    kb.get_stats = _get_stats  # type: ignore[method-assign]
    kb.to_dict = _to_dict  # type: ignore[method-assign]
    kb.search = _search  # type: ignore[method-assign]
    return kb


@pytest.fixture
def auth_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test-user"),
        email="test@example.com",
        tenant_name="test-tenant",
    )


@pytest.fixture
def admin_user(auth_user: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    return auth_user.model_copy(update={"token_scopes": ("agentflow:admin",)})


@pytest.fixture
def kb_catalog(monkeypatch):
    kb_registry.clear(global_clear=True)

    public_listing_docs = [
        {
            "document_id": "public-alpha-doc",
            "source_file": "kb/alpha.txt",
            "chunk_count": 2,
            "file_hash": "hash-alpha",
            "s3_key": "knowledge_bases/public/alpha.txt",
            "created_at": datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc),
        },
        {
            "document_id": "public-beta-doc",
            "source_file": "kb/beta.txt",
            "chunk_count": 3,
            "file_hash": "hash-beta",
            "s3_key": "knowledge_bases/public/beta.txt",
            "created_at": datetime(2025, 1, 2, 9, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2025, 1, 2, 10, 0, tzinfo=timezone.utc),
        },
    ]
    public_doc_map_docs = [
        KBDocument(
            id="public-alpha-chunk",
            content="Alpha chunk body",
            metadata={
                "source_file": "kb/alpha.txt",
                "chunk_number": 1,
                "llm_summary": "Alpha summary",
                "chunk_quality": {"token_count": 11},
                "language": "en",
            },
        ),
        KBDocument(
            id="public-beta-chunk",
            content="Beta chunk body",
            metadata={
                "source_file": "kb/beta.txt",
                "chunk_number": 2,
                "description": "Beta description",
                "chunk_quality": {"token_count": 13},
                "language": "fr",
            },
        ),
    ]
    public_kb = _build_test_kb(
        kb_id="11111111-1111-1111-1111-111111111111",
        name="PublicKB",
        description="Public KB",
        is_public=True,
        vector_db_type="pgvector",
        source_paths=["/virtual/public/alpha.txt", "/virtual/public/beta.txt"],
        vector_db=FakePgVectorDB(listing_documents=public_listing_docs, doc_map_documents=public_doc_map_docs),
        stats={
            "total_chunks": 6,
            "created_at": "2025-01-01T00:00:00Z",
            "updated_at": "2025-01-01T12:00:00Z",
            "avg_chunk_size": 500,
        },
    )

    private_listing_docs = [
        {
            "document_id": "private-gamma-doc",
            "source_file": "kb/gamma.txt",
            "chunk_count": 4,
            "file_hash": "hash-gamma",
            "s3_key": "knowledge_bases/private/gamma.txt",
            "created_at": datetime(2025, 2, 1, 9, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2025, 2, 1, 10, 0, tzinfo=timezone.utc),
        }
    ]
    private_doc_map_docs = [
        KBDocument(
            id="private-gamma-chunk",
            content="Gamma chunk body",
            metadata={
                "source_file": "kb/gamma.txt",
                "chunk_number": 3,
                "description": "Gamma description",
                "chunk_quality": {"token_count": 17},
                "language": "es",
            },
        )
    ]
    private_kb = _build_test_kb(
        kb_id="22222222-2222-2222-2222-222222222222",
        name="PrivateKB",
        description="Private KB",
        is_public=False,
        vector_db_type="pgvector",
        source_paths=["/virtual/private/gamma.txt"],
        vector_db=FakePgVectorDB(listing_documents=private_listing_docs, doc_map_documents=private_doc_map_docs),
        stats={
            "total_chunks": 4,
            "created_at": "2025-02-01T00:00:00Z",
            "updated_at": "2025-02-01T12:00:00Z",
            "avg_chunk_size": 700,
        },
    )

    fallback_documents = [
        KBDocument(
            id="fallback-search-chunk",
            content="Search fallback chunk body",
            metadata={
                "source_file": "reports/fallback.txt",
                "chunk_number": 7,
                "llm_summary": "Fallback summary",
                "chunk_quality": {"token_count": 19},
                "language": "de",
            },
        )
    ]
    fallback_kb = _build_test_kb(
        kb_id="33333333-3333-3333-3333-333333333333",
        name="FallbackKB",
        description="Fallback KB",
        is_public=True,
        vector_db_type="faiss",
        source_paths=["/virtual/fallback/report.txt"],
        vector_db=FakeSearchOnlyVectorDB(),
        stats={
            "total_chunks": 1,
            "created_at": "2025-03-01T00:00:00Z",
            "updated_at": "2025-03-01T12:00:00Z",
            "avg_chunk_size": 256,
        },
        search_documents=fallback_documents,
    )

    kbs_by_id = {
        public_kb.id: public_kb,
        private_kb.id: private_kb,
        fallback_kb.id: fallback_kb,
    }

    async def _load_from_database(
        kb_id: str,
        *,
        include_unavailable: bool = False,
    ) -> KnowledgeBase | None:
        load_calls.append(kb_id)
        return kbs_by_id.get(kb_id)

    load_calls: list[str] = []
    monkeypatch.setattr(KnowledgeBase, "load_from_database", _load_from_database)

    fake_db = FakeDatabase(
        records=[
            FakeKnowledgeBaseRecord(id=public_kb.id, name=public_kb.name, is_public=True),
            FakeKnowledgeBaseRecord(id=private_kb.id, name=private_kb.name, is_public=False),
            FakeKnowledgeBaseRecord(id=fallback_kb.id, name=fallback_kb.name, is_public=True),
        ],
        agent_rows=[
            (public_kb.id, "Public Agent"),
            (private_kb.id, "Private Agent"),
        ],
        bound_kb_ids=set(kbs_by_id),
    )

    async def _fake_get_database():
        return fake_db

    monkeypatch.setattr(list_get_endpoints, "get_database", _fake_get_database)
    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    catalog = {
        "public": public_kb,
        "private": private_kb,
        "fallback": fallback_kb,
        "fake_db": fake_db,
        "load_calls": load_calls,
    }
    yield catalog
    kb_registry.clear(global_clear=True)


def _set_dependency_override(dep, value) -> None:
    async def _override():
        return value

    app.dependency_overrides[dep] = _override


def _assert_error_detail(response, expected_detail: str) -> None:
    assert response.json()["detail"] == expected_detail


def _assert_foreign_knowledge_base_hidden(response) -> None:
    assert response.status_code == 404, response.text


def _selected_scope_headers(*, scope_id: str) -> dict[str, str]:
    return {
        "x-agentflow-scope-provider": "xplor",
        "x-agentflow-scope-type": "account",
        "x-agentflow-scope-id": scope_id,
    }


def _kb_isolation_fixture() -> dict[str, Any]:
    return json.loads(Path("tests/fixtures/scoped_policy_scenarios.v1.json").read_text(encoding="utf-8"))


def _resolved_downtown_path() -> tuple[ScopeRef, ...]:
    return tuple(ScopeRef(**segment) for segment in _kb_isolation_fixture()["paths"]["downtown"])


class _NoScopedOverrides:
    async def get_override(self, **_kwargs):
        return None


class _FixtureBindingService:
    def __init__(self, owner_by_kb_id: dict[str, dict[str, str]]) -> None:
        self._bindings: dict[tuple[str, str, str], list[ScopedResourceBinding]] = {}
        for kb_id, owner in owner_by_kb_id.items():
            key = (owner["provider"], owner["scope_type"], owner["scope_id"])
            self._bindings.setdefault(key, []).append(
                ScopedResourceBinding(
                    id=f"binding-{kb_id}",
                    provider=owner["provider"],
                    scope_type=owner["scope_type"],
                    scope_id=owner["scope_id"],
                    resource_type="knowledge_base",
                    resource_id=kb_id,
                    binding_action="add",
                    binding_document={},
                    inheritance_policy="inherit",
                    included_external_scope_ids=[],
                    excluded_external_scope_ids=[],
                    created_at=None,
                    updated_at=None,
                )
            )

    async def list_bindings(
        self,
        *,
        provider: str | None = None,
        scope_type: str | None = None,
        scope_id: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
    ) -> list[ScopedResourceBinding]:
        bindings = [binding for group in self._bindings.values() for binding in group]
        filters = {
            "provider": provider,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "resource_type": resource_type,
            "resource_id": resource_id,
        }
        return [
            binding
            for binding in bindings
            if all(expected is None or getattr(binding, field) == expected for field, expected in filters.items())
        ]

    async def get_binding(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str,
        resource_id: str,
    ) -> ScopedResourceBinding | None:
        matches = await self.list_bindings(
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        return matches[0] if matches else None


def _fixture_effective_service(owner_by_kb_id: dict[str, dict[str, str]]) -> ScopedConfigEffectiveService:
    return ScopedConfigEffectiveService(
        override_service=_NoScopedOverrides(),
        resource_binding_service=_FixtureBindingService(owner_by_kb_id),
    )


def _install_fixture_scope_services(
    monkeypatch: pytest.MonkeyPatch,
    owner_by_kb_id: dict[str, dict[str, str]],
) -> ScopedConfigEffectiveService:
    binding_service = _FixtureBindingService(owner_by_kb_id)

    async def list_bindings(
        _self,
        *,
        provider=None,
        scope_type=None,
        scope_id=None,
        resource_type=None,
        resource_id=None,
    ):
        return await binding_service.list_bindings(
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )

    async def get_binding(_self, **kwargs):
        return await binding_service.get_binding(**kwargs)

    async def list_bindings_for_path(_self, *, provider: str, path, resource_type=None, **_kwargs):
        bindings = []
        for scope in path:
            bindings.extend(
                await list_bindings(
                    _self,
                    provider=provider,
                    scope_type=scope.scope_type,
                    scope_id=scope.scope_id,
                    resource_type=resource_type,
                )
            )
        return bindings

    async def list_overrides_for_path(_self, **_kwargs):
        return []

    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings", list_bindings)
    monkeypatch.setattr(ScopedResourceBindingService, "get_binding", get_binding)
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings_for_path", list_bindings_for_path)
    monkeypatch.setattr(ScopedConfigOverrideService, "list_overrides_for_path", list_overrides_for_path)
    return ScopedConfigEffectiveService()


async def _assert_downtown_owns_local_not_airport(
    monkeypatch: pytest.MonkeyPatch,
    *,
    downtown_kb_id: str,
    airport_kb_id: str,
) -> tuple[ScopeRef, ScopeRef]:
    isolation = _kb_isolation_fixture()["knowledgeBaseIsolation"]
    downtown_owner = next(
        policy["owner"] for policy in isolation["policies"] if policy["marker"] == "ACCOUNT_DOWNTOWN_RED"
    )
    airport_owner = next(
        policy["owner"] for policy in isolation["policies"] if policy["marker"] == "ACCOUNT_AIRPORT_YELLOW"
    )
    service = _install_fixture_scope_services(
        monkeypatch,
        owner_by_kb_id={
            downtown_kb_id: downtown_owner,
            airport_kb_id: airport_owner,
        },
    )
    effective = await service.get_effective_config(provider="xplor", path=_resolved_downtown_path())
    visible_ids = {binding.resource_id for binding in effective.effective_resource_bindings}
    assert downtown_kb_id in visible_ids
    assert airport_kb_id not in visible_ids
    installed_binding_service = ScopedResourceBindingService()
    assert [
        binding.resource_id
        for binding in await installed_binding_service.list_bindings(
            provider="xplor",
            resource_type="knowledge_base",
            resource_id=airport_kb_id,
        )
    ] == [airport_kb_id]
    installed_airport = await installed_binding_service.get_binding(
        provider=airport_owner["provider"],
        scope_type=airport_owner["scope_type"],
        scope_id=airport_owner["scope_id"],
        resource_type="knowledge_base",
        resource_id=airport_kb_id,
    )
    assert installed_airport is not None
    assert installed_airport.resource_id == airport_kb_id
    return ScopeRef(**downtown_owner), ScopeRef(**airport_owner)


def _patch_chat_endpoint_dependencies(monkeypatch, *, assigned_kb_ids: list[str]) -> dict[str, Any]:
    fake_agent = FakeChatAgent()
    release_lock = AsyncMock(return_value=None)
    search_knowledge_bases = AsyncMock(return_value={"results": [], "total_results": 0})

    init_authenticated_request = AsyncMock(return_value=(user_settings_fixture(), fake_agent))
    resolve_or_create_conversation = AsyncMock(
        return_value=execution_endpoints.ConversationResolveResult(
            was_created=True,
            conversation=SimpleNamespace(id="conv_test", origin_type="user_chat", metadata={}),
        )
    )

    async def _fake_fetch_user_profile():
        return None

    async def _fake_load_prompt_configs(_user_id: str):
        return {}

    async def _fake_build_blocks(_agent_name: str, block_type: str = "dynamic", **_kwargs):  # noqa: ARG001
        return []

    async def _fake_build_registered_prompt_blocks(_agent_name: str, **_kwargs):  # noqa: ARG001
        return {}, []

    async def _fake_gather_authorized_attachment_contents(_attachment_ids, _current_user, **_kwargs):
        return []

    async def _fake_get_database():
        return FakeChatDatabase(assigned_kb_ids)

    async def _fake_prime_tenant_artifact_types_best_effort(_tenant_name: str):
        return None

    monkeypatch.setattr(execution_endpoints, "_init_authenticated_request", init_authenticated_request)
    monkeypatch.setattr(execution_endpoints, "_resolve_or_create_conversation", resolve_or_create_conversation)
    monkeypatch.setattr(chat_preparation_endpoints, "_fetch_user_profile", _fake_fetch_user_profile)
    monkeypatch.setattr(chat_preparation_endpoints, "_load_prompt_configs", _fake_load_prompt_configs)
    monkeypatch.setattr(
        chat_preparation_endpoints, "build_registered_prompt_blocks", _fake_build_registered_prompt_blocks
    )
    monkeypatch.setattr(chat_preparation_endpoints.prompt_block_registry, "build_blocks", _fake_build_blocks)
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "gather_authorized_attachment_contents",
        _fake_gather_authorized_attachment_contents,
    )
    monkeypatch.setattr(knowledge_base_scope_endpoints, "get_database", _fake_get_database)
    monkeypatch.setattr(
        execution_endpoints,
        "prime_tenant_artifact_types_best_effort",
        _fake_prime_tenant_artifact_types_best_effort,
    )
    monkeypatch.setattr(chat_preparation_endpoints, "auto_recall_archival_memory", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_preparation_endpoints,
        "auto_recall_conversations",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(request_dedup_module, "release_request_lock", release_lock)
    monkeypatch.setattr(chat_preparation_endpoints, "search_knowledge_bases_by_ids", search_knowledge_bases)
    return {
        "agent": fake_agent,
        "resolve_or_create_conversation": resolve_or_create_conversation,
        "init_authenticated_request": init_authenticated_request,
        "release_lock": release_lock,
        "search_knowledge_bases": search_knowledge_bases,
    }


async def test_list_knowledge_bases_excludes_non_owner_private_kbs(
    monkeypatch,
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
):
    expected_ids = [
        "11111111-1111-1111-1111-111111111111",
        "33333333-3333-3333-3333-333333333333",
    ]
    expected_agents = [["Public Agent"], []]
    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get("/api/v1/knowledge-bases")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert [item["id"] for item in payload] == expected_ids
        assert [item["agents"] for item in payload] == expected_agents
        assert all("defaults" not in item for item in payload)
        assert payload[0]["enrichment_completed_at"] == "2025-01-03T00:00:00+00:00"
        assert all(item["file_count"] > 0 for item in payload)
        assert all(item["chunk_count"] > 0 for item in payload)
        assert kb_catalog["load_calls"] == []
        assert any("from knowledge_bases k" in stmt.lower() for stmt in kb_catalog["fake_db"].session.statements)
        # The ``agents_map`` lookup runs through ``db.get_agent_names_by_kb``
        # rather than inline SQL, so its presence is verified by the
        # ``payload[*].agents`` assertion above instead of a statement match.
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_list_knowledge_bases_applies_search_pagination_and_access_filter(
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
):
    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(
                "/api/v1/knowledge-bases",
                params={"search": "private", "limit": 1, "offset": 0},
            )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload == []
        assert any(
            params and params.get("search") == "%private%" and params.get("limit") == 1 and params.get("offset") == 0
            for params in kb_catalog["fake_db"].session.params
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_list_knowledge_bases_requires_authentication(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/api/v1/knowledge-bases")

    assert response.status_code == 401, response.text
    _assert_error_detail(response, "Authentication required")


async def test_list_unavailable_knowledge_bases_requires_tenant_admin(
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
):
    kb_catalog["fake_db"].session._records[0].available = False
    admin_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-admin"),
        email="admin@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"],
    )

    try:
        _set_dependency_override(get_current_user, auth_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            default_catalog = await ac.get("/api/v1/knowledge-bases")
            forbidden = await ac.get(
                "/api/v1/knowledge-bases",
                params={"include_unavailable": True},
            )

        assert default_catalog.status_code == 200, default_catalog.text
        assert all(item["id"] != "11111111-1111-1111-1111-111111111111" for item in default_catalog.json())
        assert forbidden.status_code == 403, forbidden.text

        _set_dependency_override(get_current_user, admin_user)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            allowed = await ac.get(
                "/api/v1/knowledge-bases",
                params={"include_unavailable": True},
            )

        assert allowed.status_code == 200, allowed.text
        payload = allowed.json()
        assert len(payload) == 3
        assert payload[0]["available"] is False
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_availability_route_enforces_tenant_admin_and_updates_catalog(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    knowledge_base_id = "11111111-1111-1111-1111-111111111111"
    database = SimpleNamespace(
        set_db_knowledge_base_available=AsyncMock(
            return_value={
                "id": knowledge_base_id,
                "name": "PublicKB",
                "available": False,
                "changed": True,
            }
        )
    )
    get_database = AsyncMock(return_value=database)
    monkeypatch.setattr(availability_endpoints, "get_database", get_database)
    authorize_knowledge_base = AsyncMock()
    monkeypatch.setattr(
        availability_endpoints,
        "get_authorized_kb_from_database",
        authorize_knowledge_base,
    )
    monkeypatch.setattr(availability_endpoints.kb_registry, "evict", AsyncMock())
    monkeypatch.setattr(
        availability_endpoints,
        "invalidate_tenant_prompt_block_cache",
        lambda _tenant_name: None,
    )
    monkeypatch.setattr(
        availability_endpoints,
        "invalidate_tenant_runtime_caches",
        AsyncMock(),
    )
    admin_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-admin"),
        email="admin@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"],
    )

    try:
        _set_dependency_override(get_current_user, auth_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            forbidden = await ac.patch(
                f"/api/v1/knowledge-bases/{knowledge_base_id}/availability",
                json={"available": False},
            )

        assert forbidden.status_code == 403, forbidden.text
        get_database.assert_not_awaited()

        _set_dependency_override(get_current_user, admin_user)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            allowed = await ac.patch(
                f"/api/v1/knowledge-bases/{knowledge_base_id}/availability",
                json={"available": False},
            )

        assert allowed.status_code == 200, allowed.text
        assert allowed.json() == {
            "id": knowledge_base_id,
            "name": "PublicKB",
            "available": False,
        }
        database.set_db_knowledge_base_available.assert_awaited_once_with(
            knowledge_base_id,
            False,
        )
        authorize_knowledge_base.assert_awaited_once_with(
            knowledge_base_id,
            admin_user,
            request=ANY,
            write=True,
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_availability_route_rejects_malformed_kb_id_before_database_access(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    get_database = AsyncMock()
    monkeypatch.setattr(availability_endpoints, "get_database", get_database)

    try:
        _set_dependency_override(get_current_user, auth_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.patch(
                "/api/v1/knowledge-bases/not-a-uuid/availability",
                json={"available": False},
            )

        assert response.status_code == 422, response.text
        get_database.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_agent_chat_rejects_unknown_retrieval_options_at_request_boundary(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    init_authenticated_request = AsyncMock(return_value=({}, FakeChatAgent()))

    try:
        _set_dependency_override(get_current_principal, auth_user)
        monkeypatch.setattr(execution_endpoints, "_init_authenticated_request", init_authenticated_request)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/agent/test-agent/chat",
                json={
                    "message": "Need context",
                    "conversation_id": "conv-validation",
                    "message_id": "msg-validation",
                    "stream": False,
                    "knowledge_bases": ["kb-1"],
                    "retrieval_options": {"limit": 3, "reranker_model": "cohere/rerank-v3.5"},
                },
            )

        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert any(error["loc"] == ["body", "retrieval_options", "reranker_model"] for error in detail)
        init_authenticated_request.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_principal, None)


async def test_agent_chat_returns_403_when_requested_kbs_are_not_assigned(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    patched = _patch_chat_endpoint_dependencies(monkeypatch, assigned_kb_ids=["allowed-kb"])

    try:
        _set_dependency_override(get_current_principal, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/agent/test-agent/chat",
                json={
                    "message": "Need denied context",
                    "conversation_id": "conv-denied-kb",
                    "message_id": "msg-denied-kb",
                    "stream": False,
                    "knowledge_bases": ["denied-kb"],
                    "retrieval_options": {"search_type": "keyword", "limit": 3},
                },
            )

        assert response.status_code == 403, response.text
        _assert_error_detail(
            response,
            "No requested knowledge bases are assigned to this agent. Denied knowledge base IDs: denied-kb",
        )
        patched["resolve_or_create_conversation"].assert_not_awaited()
        patched["search_knowledge_bases"].assert_not_awaited()
        assert patched["agent"].run_calls == 0
        patched["release_lock"].assert_awaited_once_with(
            "test-tenant",
            "conv-denied-kb:agent:test-agent",
            "msg-denied-kb",
            owner_token=None,
        )
    finally:
        app.dependency_overrides.pop(get_current_principal, None)


async def test_agent_chat_returns_403_when_any_requested_kb_is_not_assigned(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    patched = _patch_chat_endpoint_dependencies(monkeypatch, assigned_kb_ids=["allowed-kb"])

    try:
        _set_dependency_override(get_current_principal, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/agent/test-agent/chat",
                json={
                    "message": "Need selected context",
                    "conversation_id": "conv-mixed-kb",
                    "message_id": "msg-mixed-kb",
                    "stream": False,
                    "knowledge_bases": ["allowed-kb", "denied-kb"],
                },
            )

        assert response.status_code == 403, response.text
        _assert_error_detail(
            response,
            "One or more requested knowledge bases are not assigned to this agent. "
            "Denied knowledge base IDs: denied-kb",
        )
        patched["resolve_or_create_conversation"].assert_not_awaited()
        patched["search_knowledge_bases"].assert_not_awaited()
        assert patched["agent"].run_calls == 0
        patched["release_lock"].assert_awaited_once_with(
            "test-tenant",
            "conv-mixed-kb:agent:test-agent",
            "msg-mixed-kb",
            owner_token=None,
        )
    finally:
        app.dependency_overrides.pop(get_current_principal, None)


async def test_selected_account_direct_get_hides_sibling_knowledge_base(
    monkeypatch: pytest.MonkeyPatch,
    kb_catalog,
    admin_user: AuthenticatedPrincipal,
) -> None:
    """Fails when a selected account can read a sibling account KB by known UUID."""
    airport_kb = kb_catalog["public"]
    downtown_kb = kb_catalog["private"]
    airport_kb.name = "Airport parking policy"
    airport_kb.description = "ACCOUNT_AIRPORT_YELLOW"
    downtown_kb.name = "Downtown parking policy"
    downtown_kb.description = "ACCOUNT_DOWNTOWN_RED"
    downtown_owner, airport_owner = await _assert_downtown_owns_local_not_airport(
        monkeypatch,
        downtown_kb_id=downtown_kb.id,
        airport_kb_id=airport_kb.id,
    )
    downtown_kb.owner_scope = downtown_owner
    airport_kb.owner_scope = airport_owner
    scope_resolver = AsyncMock(return_value=_resolved_downtown_path())
    monkeypatch.setattr(
        knowledge_base_scope_context,
        "require_resolved_scope_leaf",
        scope_resolver,
    )

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            local_response = await ac.get(
                f"/api/v1/knowledge-bases/{downtown_kb.id}",
                headers=_selected_scope_headers(scope_id="account-downtown"),
            )
            response = await ac.get(
                f"/api/v1/knowledge-bases/{airport_kb.id}",
                headers=_selected_scope_headers(scope_id="account-downtown"),
            )

        assert local_response.status_code == 200, local_response.text
        assert "ACCOUNT_DOWNTOWN_RED" in local_response.text
        _assert_foreign_knowledge_base_hidden(response)
        assert scope_resolver.await_count == 2
        assert "ACCOUNT_AIRPORT_YELLOW" not in response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_selected_account_direct_search_hides_sibling_marker(
    monkeypatch: pytest.MonkeyPatch,
    kb_catalog,
    admin_user: AuthenticatedPrincipal,
) -> None:
    """Fails when a selected account can search a sibling account KB by known UUID."""
    airport_kb = kb_catalog["public"]
    downtown_kb = kb_catalog["private"]
    airport_kb.name = "Airport parking policy"
    airport_kb.description = "ACCOUNT_AIRPORT_YELLOW"
    airport_kb.search = AsyncMock(
        return_value=[
            KBDocument(
                id="airport-policy-chunk",
                content="ACCOUNT_AIRPORT_YELLOW permits overnight parking.",
                metadata={"source_file": "airport-policy.txt", "chunk_index": 0},
            )
        ]
    )
    downtown_kb.name = "Downtown parking policy"
    downtown_kb.search = AsyncMock(
        return_value=[
            KBDocument(
                id="downtown-policy-chunk",
                content="ACCOUNT_DOWNTOWN_RED permits validated parking.",
                metadata={"source_file": "downtown-policy.txt", "chunk_index": 0},
            )
        ]
    )
    downtown_owner, airport_owner = await _assert_downtown_owns_local_not_airport(
        monkeypatch,
        downtown_kb_id=downtown_kb.id,
        airport_kb_id=airport_kb.id,
    )
    downtown_kb.owner_scope = downtown_owner
    airport_kb.owner_scope = airport_owner
    scope_resolver = AsyncMock(return_value=_resolved_downtown_path())
    monkeypatch.setattr(
        knowledge_base_scope_context,
        "require_resolved_scope_leaf",
        scope_resolver,
    )

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            local_response = await ac.post(
                f"/api/v1/knowledge-bases/{downtown_kb.id}/search",
                headers=_selected_scope_headers(scope_id="account-downtown"),
                json={"query": "validated parking", "search_type": "keyword"},
            )
            response = await ac.post(
                f"/api/v1/knowledge-bases/{airport_kb.id}/search",
                headers=_selected_scope_headers(scope_id="account-downtown"),
                json={"query": "overnight parking", "search_type": "keyword"},
            )

        assert local_response.status_code == 200, local_response.text
        assert "ACCOUNT_DOWNTOWN_RED" in local_response.text
        _assert_foreign_knowledge_base_hidden(response)
        assert scope_resolver.await_count == 2
        assert "ACCOUNT_AIRPORT_YELLOW" not in response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_selected_account_delete_hides_sibling_and_has_no_side_effect(
    monkeypatch: pytest.MonkeyPatch,
    kb_catalog,
    admin_user: AuthenticatedPrincipal,
) -> None:
    """Fails when a selected account can delete a sibling account KB by known UUID."""
    airport_kb = kb_catalog["public"]
    downtown_kb = kb_catalog["private"]
    airport_kb.name = "Airport parking policy"
    downtown_kb.name = "Downtown parking policy"
    downtown_owner, airport_owner = await _assert_downtown_owns_local_not_airport(
        monkeypatch,
        downtown_kb_id=downtown_kb.id,
        airport_kb_id=airport_kb.id,
    )
    downtown_kb.owner_scope = downtown_owner
    airport_kb.owner_scope = airport_owner
    delete_resources = AsyncMock()
    invalidate_caches = AsyncMock()
    monkeypatch.setattr(delete_endpoints, "delete_kb_resources", delete_resources)
    monkeypatch.setattr(delete_endpoints, "invalidate_tenant_runtime_caches", invalidate_caches)
    scope_resolver = AsyncMock(return_value=_resolved_downtown_path())
    monkeypatch.setattr(
        knowledge_base_scope_context,
        "require_resolved_scope_leaf",
        scope_resolver,
    )

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            local_response = await ac.delete(
                f"/api/v1/knowledge-bases/{downtown_kb.id}",
                headers=_selected_scope_headers(scope_id="account-downtown"),
            )
            assert local_response.status_code == 200, local_response.text
            delete_resources.assert_awaited_once_with(downtown_kb)
            invalidate_caches.assert_awaited_once()
            delete_resources.reset_mock()
            invalidate_caches.reset_mock()
            response = await ac.delete(
                f"/api/v1/knowledge-bases/{airport_kb.id}",
                headers=_selected_scope_headers(scope_id="account-downtown"),
            )

        assert response.status_code == 404, response.text
        assert scope_resolver.await_count == 2
        delete_resources.assert_not_awaited()
        invalidate_caches.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_selected_scope_catalog_matches_real_product_hq_account_binding_inheritance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises real binding reduction before asserting the selected-scope catalog."""
    fixture = _kb_isolation_fixture()
    isolation = fixture["knowledgeBaseIsolation"]
    policies = [policy for policy in isolation["policies"] if policy["owner"] is not None]
    records = [
        FakeKnowledgeBaseRecord(
            id=policy["id"],
            name=policy["name"],
            description=policy["marker"],
            is_public=True,
            owner_provider=policy["owner"]["provider"],
            owner_scope_type=policy["owner"]["scope_type"],
            owner_scope_id=policy["owner"]["scope_id"],
        )
        for policy in policies
    ]
    fake_db = FakeDatabase(records=records, agent_rows=[], bound_kb_ids={record.id for record in records})
    paths = {name: tuple(ScopeRef(**segment) for segment in raw_path) for name, raw_path in fixture["paths"].items()}
    _install_fixture_scope_services(monkeypatch, {policy["id"]: policy["owner"] for policy in policies})

    async def resolve_selected_scope(*, provider_id: str, scope_type: str, scope_id: str, **_kwargs):
        path = next(path for path in paths.values() if path[-1].scope_id == scope_id)
        assert (provider_id, scope_type, scope_id) == (
            path[-1].provider,
            path[-1].scope_type,
            path[-1].scope_id,
        )
        return path

    monkeypatch.setattr(knowledge_base_scope_context, "require_resolved_scope_leaf", resolve_selected_scope)
    monkeypatch.setattr(list_get_endpoints, "get_database", AsyncMock(return_value=fake_db))

    marker_by_id = {policy["id"]: policy["marker"] for policy in policies}
    requests = [(user["id"], user["path"]) for user in isolation["users"]]

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            for user_id, path_name in requests:
                principal = authenticated_principal_fixture(
                    user_id=canonical_test_user_id(f"auth0|{user_id}"),
                    email=f"{user_id}@example.com",
                    tenant_name=isolation["tenant"],
                    token_scopes=["agentflow:admin"],
                )
                _set_dependency_override(get_current_user, principal)
                leaf = paths[path_name][-1]
                response = await ac.get(
                    "/api/v1/knowledge-bases",
                    headers={
                        "x-agentflow-scope-provider": leaf.provider,
                        "x-agentflow-scope-type": leaf.scope_type,
                        "x-agentflow-scope-id": leaf.scope_id,
                    },
                )
                assert response.status_code == 200, response.text
                visible_ids = {item["id"] for item in response.json()}
                expected_ids = set(isolation["expectedVisiblePolicyIds"][path_name])
                assert visible_ids == expected_ids
                response_markers = {item["description"] for item in response.json()}
                assert response_markers == {marker_by_id[kb_id] for kb_id in expected_ids}
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_selected_account_catalog_ignores_binding_on_unrelated_branch(
    monkeypatch: pytest.MonkeyPatch,
    admin_user: AuthenticatedPrincipal,
) -> None:
    """A Downtown-only binding cannot hide a product KB from Airport."""
    fixture = _kb_isolation_fixture()
    isolation = fixture["knowledgeBaseIsolation"]
    product_policy = next(policy for policy in isolation["policies"] if policy["marker"] == "PRODUCT_GLOBAL_BLUE")
    product_kb = FakeKnowledgeBaseRecord(
        id=product_policy["id"],
        name=product_policy["name"],
        description=product_policy["marker"],
        is_public=True,
        owner_provider=product_policy["owner"]["provider"],
        owner_scope_type=product_policy["owner"]["scope_type"],
        owner_scope_id=product_policy["owner"]["scope_id"],
    )
    airport_path = tuple(ScopeRef(**segment) for segment in fixture["paths"]["airport"])
    list_path_bindings = AsyncMock(return_value=[])
    fake_db = FakeDatabase(records=[product_kb], agent_rows=[])
    monkeypatch.setattr(
        knowledge_base_scope_context,
        "require_resolved_scope_leaf",
        AsyncMock(return_value=airport_path),
    )
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings_for_path", list_path_bindings)
    monkeypatch.setattr(list_get_endpoints, "get_database", AsyncMock(return_value=fake_db))

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(
                "/api/v1/knowledge-bases",
                headers=_selected_scope_headers(scope_id=airport_path[-1].scope_id),
            )

        assert response.status_code == 200, response.text
        assert {item["id"] for item in response.json()} == {product_kb.id}
        assert fake_db.session.params[-1]["path_bound_kb_ids"] == []
        list_path_bindings.assert_awaited_once_with(
            provider="xplor",
            path=airport_path,
            resource_type="knowledge_base",
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_selected_account_catalog_excludes_ownerless_legacy_knowledge_base(
    monkeypatch: pytest.MonkeyPatch,
    admin_user: AuthenticatedPrincipal,
) -> None:
    """Records the approved strict-mode policy change from the current compatibility fallback."""
    isolation = _kb_isolation_fixture()["knowledgeBaseIsolation"]
    selected_policy = next(policy for policy in isolation["policies"] if policy["marker"] == "ACCOUNT_DOWNTOWN_RED")
    legacy_policy = next(policy for policy in isolation["policies"] if policy["marker"] == "LEGACY_UNBOUND_BLACK")
    records = [
        FakeKnowledgeBaseRecord(
            id=policy["id"],
            name=policy["name"],
            description=policy["marker"],
            is_public=True,
            owner_provider=policy["owner"]["provider"] if policy["owner"] is not None else None,
            owner_scope_type=policy["owner"]["scope_type"] if policy["owner"] is not None else None,
            owner_scope_id=policy["owner"]["scope_id"] if policy["owner"] is not None else None,
        )
        for policy in (selected_policy, legacy_policy)
    ]
    fake_db = FakeDatabase(records=records, agent_rows=[], bound_kb_ids={selected_policy["id"]})
    _install_fixture_scope_services(monkeypatch, {selected_policy["id"]: selected_policy["owner"]})
    monkeypatch.setattr(list_get_endpoints, "get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(
        knowledge_base_scope_context,
        "require_resolved_scope_leaf",
        AsyncMock(return_value=_resolved_downtown_path()),
    )

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(
                "/api/v1/knowledge-bases",
                headers=_selected_scope_headers(scope_id="account-downtown"),
            )

        assert response.status_code == 200, response.text
        visible_ids = {item["id"] for item in response.json()}
        assert visible_ids == {selected_policy["id"]}
        assert "LEGACY_UNBOUND_BLACK" not in response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("mode", ["compatible", "strict_creation", "strict"])
async def test_scope_catalog_cannot_be_bypassed_by_omitting_headers(
    monkeypatch: pytest.MonkeyPatch,
    admin_user: AuthenticatedPrincipal,
    mode: str,
) -> None:
    """Dropping the browser selection must not restore tenant-wide KB reads."""
    sibling = FakeKnowledgeBaseRecord(
        id=str(uuid4()),
        name="Airport-only policy",
        description="SIBLING_SCOPE_SECRET",
        is_public=True,
        owner_provider="xplor",
        owner_scope_type="account",
        owner_scope_id="airport",
    )
    legacy = FakeKnowledgeBaseRecord(id=str(uuid4()), name="Legacy", is_public=True)
    fake_db = FakeDatabase(records=[sibling, legacy], agent_rows=[])
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", mode)
    monkeypatch.setattr(list_get_endpoints, "get_database", AsyncMock(return_value=fake_db))

    try:
        _set_dependency_override(get_current_user, admin_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get("/api/v1/knowledge-bases")

        if mode == "strict":
            assert response.status_code == 403
            assert response.json()["detail"] == "Knowledge-base scope selection is required."
            assert fake_db.session.statements == []
        else:
            assert response.status_code == 200, response.text
            assert [item["id"] for item in response.json()] == [legacy.id]
        assert "SIBLING_SCOPE_SECRET" not in response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize(
    ("kb_key", "expected_file_count", "expected_chunk_count"),
    [
        ("public", 2, 6),
    ],
)
async def test_get_knowledge_base_returns_summary_for_authenticated_user(
    monkeypatch,
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
    kb_key: str,
    expected_file_count: int,
    expected_chunk_count: int,
):
    kb = kb_catalog[kb_key]

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["id"] == kb.id
        assert payload["name"] == kb.name
        assert payload["is_public"] is kb.is_public
        assert payload["created_by_user_id"] == kb.created_by_user_id
        assert "defaults" not in payload
        assert payload["file_count"] == expected_file_count
        assert payload["chunk_count"] == expected_chunk_count
        assert payload["files"]
        assert payload["processing_stats"]["total_files"] == expected_file_count
        assert payload["processing_stats"]["total_chunks"] == payload["chunk_count"]
        assert kb.initialize_calls == 1
        if kb_key == "public":
            assert [file_info["filename"] for file_info in payload["files"]] == ["alpha.txt", "beta.txt"]
            assert payload["processing_stats"]["total_characters"] == 2500
            assert payload["processing_stats"]["total_words"] == 500
        else:
            assert payload["files"][0]["filename"] == "gamma.txt"
            assert payload["processing_stats"]["total_characters"] == 2000
            assert payload["processing_stats"]["total_words"] == 400
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_get_private_knowledge_base_returns_404_for_non_owner(
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
):
    kb = kb_catalog["private"]

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}")

        assert response.status_code == 404
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_get_private_knowledge_base_returns_summary_for_owner(
    kb_catalog,
):
    kb = kb_catalog["private"]
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-test-user"),
        email="owner@example.com",
        tenant_name="test-tenant",
    )

    try:
        _set_dependency_override(get_current_user, owner)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["id"] == kb.id
        assert payload["is_public"] is False
        assert payload["created_by_user_id"] == canonical_test_user_id("auth0|kb-test-user")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_get_knowledge_base_requires_authentication(monkeypatch, kb_catalog):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    kb = kb_catalog["public"]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}")

    assert response.status_code == 401, response.text
    _assert_error_detail(response, "Authentication required")
    assert kb.initialize_calls == 0


async def test_browse_kb_content_returns_chunks_with_frontend_fields(kb_catalog, auth_user: AuthenticatedPrincipal):
    kb = kb_catalog["public"]
    kb._vector_db = _browse_pgvector_db(
        table_name="kb_documents",
        kb_id=kb.id,
        rows=[
            {
                "id": "public-alpha-chunk",
                "content": "Alpha chunk body",
                "chunk_metadata": {"source_file": "kb/alpha.txt", "chunk_number": 1},
            },
            {
                "id": "public-beta-chunk",
                "content": "Beta chunk body",
                "chunk_metadata": {"source_file": "kb/beta.txt", "chunk_number": 2},
            },
        ],
    )

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content", params={"page_size": 10})

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["filter"] == {"source_file": None}
        assert payload["total_chunks"] == 2
        assert payload["page"] == 1
        assert payload["page_size"] == 10
        assert payload["has_next"] is False
        assert payload["has_previous"] is False
        assert [chunk["source_file"] for chunk in payload["chunks"]] == ["kb/alpha.txt", "kb/beta.txt"]
        assert [chunk["chunk_index"] for chunk in payload["chunks"]] == [1, 2]
        assert payload["chunks"][0]["content"] == "Alpha chunk body"
        assert payload["chunks"][0]["char_count"] == len("Alpha chunk body")
        assert payload["chunks"][0]["word_count"] == 3
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_browse_kb_content_filters_denied_files_before_count_and_pagination(
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
):
    kb = kb_catalog["public"]
    kb._vector_db = _browse_pgvector_db(
        table_name="kb_documents",
        kb_id=kb.id,
        rows=[
            {
                "id": "denied-1",
                "content": "Denied first",
                "document_id": "denied-doc-1",
                "chunk_metadata": {"document_id": "denied-doc-1", "source_file": "denied-1.md"},
            },
            {
                "id": "denied-2",
                "content": "Denied second",
                "document_id": "denied-doc-2",
                "chunk_metadata": {"document_id": "denied-doc-2", "source_file": "denied-2.md"},
            },
            {
                "id": "allowed-1",
                "content": "Allowed first",
                "document_id": "allowed-doc-1",
                "chunk_metadata": {"document_id": "allowed-doc-1", "source_file": "allowed-1.md"},
            },
            {
                "id": "allowed-2",
                "content": "Allowed second",
                "document_id": "allowed-doc-2",
                "chunk_metadata": {"document_id": "allowed-doc-2", "source_file": "allowed-2.md"},
            },
        ],
    )
    scoped_user = auth_user.model_copy(
        update={
            "runtime_provider": "fake",
            "runtime_scope_path": ({"provider": "fake", "scopeType": "account", "scopeId": "athens"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "partitioned",
                            "resource_type": "managed_file",
                            "resource_id": f"{kb.id}/denied-doc-{index}",
                            "binding_action": "remove",
                            "enabled": False,
                            "binding_document": {},
                            "scope_type": "account",
                            "scope_id": "athens",
                        }
                        for index in (1, 2)
                    ]
                }
            },
        }
    )
    kb.owner_scope = ScopeRef(provider="fake", scope_type="account", scope_id="athens")

    try:
        _set_dependency_override(get_current_user, scoped_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content", params={"page_size": 2})

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["total_chunks"] == 2
        assert [chunk["id"] for chunk in payload["chunks"]] == ["allowed-1", "allowed-2"]
        assert payload["has_next"] is False
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("table_name", ["kb_documents", "standalone_kb_documents"])
async def test_browse_kb_content_reads_existing_pgvector_table_without_ddl(
    kb_catalog,
    auth_user: AuthenticatedPrincipal,
    table_name: str,
):
    kb = kb_catalog["public"]
    chunk_id = str(uuid4())
    vector_db = _browse_pgvector_db(
        table_name=table_name,
        kb_id=kb.id,
        rows=[
            {
                "id": chunk_id,
                "content": f"Chunk from {table_name}",
                "chunk_metadata": {
                    "source_file": f"{table_name}/guide.txt",
                    "chunk_number": 4,
                },
            }
        ],
    )
    kb._vector_db = vector_db

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content", params={"page_size": 10})

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["total_chunks"] == 1
        assert payload["chunks"][0]["id"] == chunk_id
        assert payload["chunks"][0]["content"] == f"Chunk from {table_name}"
        assert payload["chunks"][0]["source_file"] == f"{table_name}/guide.txt"

        vector_db._ensure_pool.assert_awaited_once_with()
        vector_db._bootstrap.assert_not_awaited()
        assert len(vector_db.connection.statements) == 2

        count_statement, count_params = vector_db.connection.statements[0]
        page_statement, page_params = vector_db.connection.statements[1]
        assert count_statement == f"SELECT COUNT(*) FROM {table_name} WHERE kb_id = $1::uuid"
        assert f"FROM {table_name} WHERE kb_id = $1::uuid" in page_statement
        assert count_params == (kb.id,)
        assert page_params == (kb.id, 10, 0)
        assert all(
            statement.lstrip().upper().startswith("SELECT ")
            and not any(ddl in statement.upper() for ddl in ("CREATE ", "ALTER ", " INDEX "))
            for statement, _params in vector_db.connection.statements
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_browse_kb_content_flattened_returns_table_rows(kb_catalog, auth_user: AuthenticatedPrincipal):
    kb = kb_catalog["public"]
    kb._vector_db = _browse_pgvector_db(
        table_name="kb_documents",
        kb_id=kb.id,
        rows=[
            {
                "id": "flattened-chunk",
                "content": "Flattened chunk body",
                "chunk_metadata": {
                    "source_file": "reports/flattened.txt",
                    "chunk_number": 7,
                    "llm_summary": "Flattened summary",
                    "chunk_quality": {"token_count": 19},
                    "language": "de",
                },
            }
        ],
    )

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content", params={"flatten": "true"})

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["filter"] == {"source_file": None}
        assert payload["pagination"]["total_chunks"] == 1
        assert payload["pagination"]["page"] == 1
        assert payload["pagination"]["page_size"] == 20
        assert payload["rows"][0]["source_file"] == "reports/flattened.txt"
        assert payload["rows"][0]["chunk_index"] == 7
        assert payload["rows"][0]["description"] == "Flattened summary"
        assert payload["rows"][0]["token_count"] == 19
        assert payload["rows"][0]["language"] == "de"
        assert payload["columns"] == [
            "source_file",
            "chunk_id",
            "chunk_index",
            "description",
            "token_count",
            "language",
            "keywords",
            "created_date",
            "modified_date",
        ]
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_browse_kb_content_rejects_non_pgvector_kb(kb_catalog, auth_user: AuthenticatedPrincipal):
    kb = kb_catalog["fallback"]

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content")

        assert response.status_code == 500, response.text
        assert "unsupported vector_db_type 'faiss'" in response.json()["detail"]
        assert kb.search_calls == 0
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_browse_kb_content_surfaces_database_failure_as_500(kb_catalog, auth_user: AuthenticatedPrincipal):
    """A failing chunk query must return 500, not a 200 empty page that hides the outage."""
    kb = kb_catalog["public"]
    vdb = _browse_pgvector_db(table_name="kb_documents", kb_id=kb.id, rows=[])

    async def _db_down(_statement: str, *_params: Any) -> int:
        raise RuntimeError("connection refused")

    vdb.connection.fetchval = _db_down  # type: ignore[method-assign]
    kb._vector_db = vdb

    try:
        _set_dependency_override(get_current_user, auth_user)

        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.get(f"/api/v1/knowledge-bases/{kb.id}/content")

        assert response.status_code == 500, response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_create_from_files_rejects_empty_zip_payload(monkeypatch, admin_user: AuthenticatedPrincipal):
    async def _noop_validate_kb_config(**_kwargs):
        return None

    monkeypatch.setattr(create_from_files_endpoints, "validate_kb_config", _noop_validate_kb_config)

    try:
        _set_dependency_override(get_current_user, admin_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/knowledge-bases",
                files=[("files", ("empty.zip", b"", "application/zip"))],
                data={
                    "name": "empty-payload-kb",
                    "description": "empty upload test",
                    "vector_db_type": "pgvector",
                },
            )

        assert response.status_code == 400, response.text
        _assert_error_detail(response, "Archive file is empty")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_create_from_files_rejects_unsafe_zip_member(monkeypatch, admin_user: AuthenticatedPrincipal):
    async def _noop_validate_kb_config(**_kwargs):
        return None

    monkeypatch.setattr(create_from_files_endpoints, "validate_kb_config", _noop_validate_kb_config)

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zip_file:
        zip_file.writestr("../evil.txt", "nope")
    zip_payload = zip_buffer.getvalue()

    try:
        _set_dependency_override(get_current_user, admin_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/knowledge-bases",
                files=[("files", ("bundle.zip", zip_payload, "application/zip"))],
                data={"name": "unsafe-zip-kb", "description": "zip upload test", "vector_db_type": "pgvector"},
            )

        assert response.status_code == 400, response.text
        assert "Unsafe zip entry path" in response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_create_from_files_processes_only_supported_files_from_zip(
    monkeypatch, admin_user: AuthenticatedPrincipal
):
    async def _noop_validate_kb_config(**_kwargs):
        return None

    async def _noop_validate_uploaded_files(_files):
        return None

    saved_filenames: list[str] = []

    async def _fake_save_uploaded_files(files, _name: str):
        saved_filenames.extend([f.filename for f in files])
        return [f"/tmp/{f.filename}" for f in files]

    class _FakeCreatedKB:
        def __init__(self):
            self.id = "33333333-3333-3333-3333-333333333333"
            self.name = "zip-kb"

        def to_dict(self) -> dict[str, Any]:
            return {"name": self.name, "source_type": "file"}

    indexed_kbs: list[Any] = []

    async def _fake_process_and_index_kb(kb):
        indexed_kbs.append(kb)
        return {"doc-keep.txt"}

    async def _noop_async(*_args, **_kwargs):
        return None

    monkeypatch.setattr(create_from_files_endpoints, "validate_kb_config", _noop_validate_kb_config)
    monkeypatch.setattr(create_from_files_endpoints, "validate_uploaded_files", _noop_validate_uploaded_files)
    monkeypatch.setattr(create_from_files_endpoints, "save_uploaded_files", _fake_save_uploaded_files)
    monkeypatch.setattr(create_from_files_endpoints, "determine_source_type", lambda _paths: "file")
    monkeypatch.setattr(create_from_files_endpoints, "parse_json_field", lambda _v, _f: None)
    monkeypatch.setattr(create_from_files_endpoints, "parse_multi_vector_fields", lambda _v: [])
    monkeypatch.setattr(create_from_files_endpoints, "parse_field_alphas", lambda _v: {})
    monkeypatch.setattr(create_from_files_endpoints, "create_kb_instance", lambda **_kwargs: _FakeCreatedKB())
    monkeypatch.setattr(create_from_files_endpoints, "process_and_index_kb", _fake_process_and_index_kb)
    monkeypatch.setattr(create_from_files_endpoints, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_files_endpoints, "assign_kb_to_main_agent", _noop_async)

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zip_file:
        zip_file.writestr("keep.txt", "supported content")
        zip_file.writestr("ignore.exe", "unsupported content")
    zip_payload = zip_buffer.getvalue()

    try:
        _set_dependency_override(get_current_user, admin_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/knowledge-bases",
                files=[("files", ("bundle.zip", zip_payload, "application/zip"))],
                data={"name": "zip-kb", "description": "zip upload test", "vector_db_type": "pgvector"},
            )

        assert response.status_code == 201, response.text
        payload = response.json()
        assert payload["id"] == "33333333-3333-3333-3333-333333333333"
        assert payload["status"] == "completed"
        # Zip filtering happens before save/index: only the supported entry
        # reaches disk, and the created KB is handed to the index build.
        assert saved_filenames == ["keep.txt"]
        assert [kb.id for kb in indexed_kbs] == ["33333333-3333-3333-3333-333333333333"]
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_create_from_files_initializes_the_committed_kb(
    monkeypatch: pytest.MonkeyPatch,
    admin_user: AuthenticatedPrincipal,
    tmp_path,
) -> None:
    # This test supplies its own database double; keep the CI cleanup fixture from
    # probing the disposable integration database before the mocked save runs.
    monkeypatch.delenv("DATABASE_URL", raising=False)

    class EmptyResult:
        @staticmethod
        def scalar_one_or_none() -> None:
            return None

    class Session:
        def __init__(self) -> None:
            self.commit_count = 0

        async def execute(self, _statement: object) -> EmptyResult:
            return EmptyResult()

        @staticmethod
        def add(_record: object) -> None:
            return None

        async def commit(self) -> None:
            self.commit_count += 1

    class SessionContext:
        def __init__(self, session: Session) -> None:
            self.session = session

        async def __aenter__(self) -> Session:
            return self.session

        async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> bool:
            return False

    class Database:
        def __init__(self, session: Session) -> None:
            self.session = session

        def async_session_factory(self) -> SessionContext:
            return SessionContext(self.session)

    class S3Service:
        @staticmethod
        async def upload_kb_file(*, kb_id: str, local_file_path: str) -> str:
            assert local_file_path == str(saved_file)
            return f"knowledge_bases/{kb_id}/{Path(local_file_path).name}"

    class Embedder:
        @staticmethod
        async def initialize() -> None:
            return None

    async def _noop_validate_kb_config(**_kwargs: object) -> None:
        return None

    async def _noop_validate_uploaded_files(_files: list[Any]) -> None:
        return None

    saved_file = tmp_path / "source.txt"
    saved_file.write_text("enterprise-ready content")

    async def _save_uploaded_files(_files: list[Any], _name: str) -> list[str]:
        return [str(saved_file)]

    indexed_sets: list[set[str]] = []

    async def _build_or_load(kb: KnowledgeBase, *, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is False
        if not kb._db_backed:
            raise RuntimeError(f"KnowledgeBase '{kb.id}' must be persisted before source documents can be indexed")
        indexed_sets.append({"source-document"})
        return {"source-document"}

    async def _noop_async(*_args: object, **_kwargs: object) -> None:
        return None

    from framework.knowledge import knowledge_base

    session = Session()
    monkeypatch.setattr(knowledge_base, "get_database", AsyncMock(return_value=Database(session)))
    monkeypatch.setattr(knowledge_base, "get_tenant_s3_bucket_name", lambda tenant: f"bucket-{tenant}")
    monkeypatch.setattr(knowledge_base, "get_s3_service", lambda _tenant: S3Service())
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _kb: Embedder()))
    monkeypatch.setattr(KnowledgeBase, "build_or_load", _build_or_load)
    monkeypatch.setattr(create_from_files_endpoints, "validate_kb_config", _noop_validate_kb_config)
    monkeypatch.setattr(create_from_files_endpoints, "validate_uploaded_files", _noop_validate_uploaded_files)
    monkeypatch.setattr(create_from_files_endpoints, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(create_from_files_endpoints, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_files_endpoints, "assign_kb_to_main_agent", _noop_async)

    try:
        _set_dependency_override(get_current_user, admin_user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/knowledge-bases",
                files=[("files", ("source.txt", b"enterprise-ready content", "text/plain"))],
                data={"name": "persisted-kb", "description": "Persistence regression", "vector_db_type": "pgvector"},
            )

        assert response.status_code == 201, response.text
        payload = response.json()
        assert payload["status"] == "completed"
        # The committed KB must actually be indexed: build_or_load ran exactly
        # once (against the persisted row — the fake raises otherwise).
        assert indexed_sets == [{"source-document"}]
        assert session.commit_count == 1
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_update_kb_chunk_size_null_over_the_wire_switches_to_auto(
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
):
    """A real ``PUT {"chunk_size": null}`` must land in ``model_fields_set``
    through FastAPI's request parsing (switching the KB to auto sizing), and
    the response model must carry ``requires_reindex`` to the caller —
    ``KnowledgeBaseUpdateResponse`` silently dropped it before it grew the
    field, because ``response_model`` discards unknown keys."""
    from app.endpoints.knowledge_bases import update as update_endpoints

    class _FakeKB:
        id = "44444444-4444-4444-4444-444444444444"
        name = "Files KB"
        description = "File knowledge base"
        source_type = "file"
        source_paths = ["/uploads/doc.md"]
        source_config: dict = {}
        chunk_size: int | None = 1000
        overlap_percentage = 0.15
        updated_at = None
        _tenant = "test-tenant"

        async def save_to_database(self):
            pass

        def to_dict(self):
            return {"chunk_size": self.chunk_size}

    kb = _FakeKB()

    async def fake_get_authorized_kb(_id, _user, *, request=None, write=False):
        return kb

    monkeypatch.setattr(update_endpoints, "get_authorized_kb_from_database", fake_get_authorized_kb)
    monkeypatch.setattr(update_endpoints, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    try:
        _set_dependency_override(get_current_user, auth_user)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.put(f"/api/v1/knowledge-bases/{kb.id}", json={"chunk_size": None})
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert kb.chunk_size is None
    assert payload["updated_fields"] == ["chunk_size"]
    assert payload["requires_reindex"] is True
    assert payload["configuration"]["chunk_size"] is None
