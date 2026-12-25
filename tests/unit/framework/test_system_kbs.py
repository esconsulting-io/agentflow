from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.knowledge.system_kbs import (
    SYSTEM_KB_SPECS,
    SystemKBSpec,
    reindex_system_kb_sources,
    sync_system_kb_catalog,
    system_kb,
)


@pytest.fixture(autouse=True)
def isolate_requirement_persistence(monkeypatch):
    # These cases exercise KB catalog ownership; grant lifecycles use real PostgreSQL.
    monkeypatch.setattr("agentflow_core.knowledge.system_kbs.sync_agent_tool_requirements", AsyncMock(return_value=0))


class _Result:
    def __init__(self, *, rowcount: int = 0, rows: list[Any] | None = None) -> None:
        self.rowcount = rowcount
        self._rows = rows or []

    def fetchall(self) -> list[Any]:
        return self._rows

    def fetchone(self) -> Any | None:
        return None

    def all(self) -> list[Any]:
        return self._rows

    def scalar_one(self) -> Any:
        return "0"


class _Session:
    def __init__(self) -> None:
        self.executed: list[tuple[str, dict[str, Any] | None]] = []
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        self.executed.append((str(statement), params))
        return _Result(rowcount=1)

    async def scalar(self, statement: Any, params: dict[str, Any] | None = None) -> str:
        self.executed.append((str(statement), params))
        return "11111111-1111-1111-1111-111111111111"

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        try:
            yield
        except BaseException:
            await self.rollback()
            raise
        await self.commit()


@pytest.fixture(autouse=True)
def _tenant_default_embedding_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import agentflow_core.knowledge.system_kbs as system_kbs_module

    monkeypatch.setattr(
        system_kbs_module,
        "resolve_tenant_model",
        AsyncMock(
            return_value=SimpleNamespace(model="openai/text-embedding-3-small", policy=SimpleNamespace(mode="platform"))
        ),
    )


class _DB:
    def __init__(self) -> None:
        self.session = _Session()

    def async_session_factory(self) -> _Session:
        return self.session


@pytest.mark.parametrize(
    ("tags", "error_type", "expected"),
    [
        ("sales", TypeError, "tags must be a list"),
        (["sales", "sales"], ValueError, "duplicate value 'sales'"),
        ([" sales"], ValueError, "cannot contain leading or trailing whitespace"),
        ([""], ValueError, "cannot be blank"),
    ],
)
def test_system_kb_rejects_repaired_tags(tags: object, error_type: type[Exception], expected: str) -> None:
    with pytest.raises(error_type, match=expected):
        system_kb(
            id="11111111-2222-3333-4444-555555555555",
            name="Invalid Tags",
            description="Invalid tags",
            agents=["MainAgent"],
            tags=tags,  # type: ignore[arg-type]
        )


def test_system_kb_preserves_exact_tags() -> None:
    try:
        system_kb(
            id="11111111-2222-3333-4444-555555555555",
            name="Exact Tags",
            description="Exact tags",
            agents=["MainAgent"],
            tags=["sales", "playbook"],
        )

        assert SYSTEM_KB_SPECS["Exact Tags"].config["tags"] == ["sales", "playbook"]
    finally:
        SYSTEM_KB_SPECS.pop("Exact Tags", None)


async def test_sync_system_kbs_uses_insert_only_assignment_defaults():
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Playbook",
        description="Shared playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path=None,
        config={},
    )

    await sync_system_kb_catalog(db, specs=[spec], tenant="contoso")

    assignment_statements = [
        statement
        for statement, params in db.session.executed
        if params
        and params.get("agent_id") == "11111111-1111-1111-1111-111111111111"
        and params.get("kb_id") == spec.id
    ]
    assert len(assignment_statements) == 1
    assert "ON CONFLICT (agent_id, knowledge_base_id)" in assignment_statements[0]
    assert "DO NOTHING" in assignment_statements[0]
    assert not any(
        "UPDATE agent_knowledge_bases" in statement and params and params.get("kb_id") == spec.id
        for statement, params in db.session.executed
    )
    kb_upsert = next(
        statement
        for statement, params in db.session.executed
        if params and params.get("id") == spec.id and "INSERT INTO knowledge_bases" in statement
    )
    assert "COALESCE(knowledge_bases.extra_metadata, '{}'::jsonb)" in kb_upsert
    assert "|| EXCLUDED.extra_metadata" in kb_upsert
    assert "owner_provider" not in kb_upsert
    assert "available =" not in kb_upsert
    # Stored models are read before the lock, so a new KB's default model resolves outside it (QRY-2).
    assert "FROM knowledge_bases WHERE id = ANY" in db.session.executed[0][0]
    # The catalog lock waits at most 5s, then the transaction's previous lock_timeout comes back.
    assert db.session.executed[1][1] == {"lock": "5000ms"}
    assert db.session.executed[2] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))",
        {"lock_key": "agentflow:system-kb-catalog-sync:v1"},
    )
    assert db.session.executed[3][1] == {"previous": "0"}
    assert db.session.commits == 1
    assert db.session.rollbacks == 0


async def test_sync_system_kbs_deactivates_removed_managed_kbs():
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Playbook",
        description="Shared playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path=None,
        config={},
    )

    stats = await sync_system_kb_catalog(db, specs=[spec], tenant="contoso")

    stale_kb_statements = [
        statement
        for statement, params in db.session.executed
        if params and params.get("active_spec_ids") == [spec.id] and "UPDATE knowledge_bases" in statement
    ]
    assert stale_kb_statements
    assert "managed_by" in stale_kb_statements[0]
    assert stats["kbs_deactivated"] == 1


async def test_sync_system_kbs_empty_catalog_deactivates_all_managed_rows_and_assignments():
    db = _DB()

    stats = await sync_system_kb_catalog(db, specs=[], tenant="contoso")

    statements = [statement for statement, _params in db.session.executed]
    assert not any("INSERT INTO knowledge_bases" in statement for statement in statements)

    assignment_deactivation = next(
        statement
        for statement in statements
        if "UPDATE agent_knowledge_bases" in statement and "FROM knowledge_bases kb, agents a" in statement
    )
    assert "a.is_system_agent = true" in assignment_deactivation
    assert "kb.extra_metadata @>" in assignment_deactivation
    assert '"managed_by": "system_kb"' in assignment_deactivation

    kb_deactivation = next(
        statement
        for statement in statements
        if "UPDATE knowledge_bases" in statement and "SET archived_at = NOW()" in statement
    )
    assert "extra_metadata @>" in kb_deactivation
    assert '"managed_by": "system_kb"' in kb_deactivation
    assert stats["kbs_deactivated"] == 1
    assert stats["kb_assignments_pruned"] == 1


async def test_sync_system_kbs_with_sources_stays_catalog_only(monkeypatch: pytest.MonkeyPatch):
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Source Playbook",
        description="Source-backed playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path="knowledge_bases/source_playbook.md",
        config={"source_type": "file"},
    )

    async def fail_load_from_database(_kb_id: str):
        raise AssertionError("catalog sync must not load KnowledgeBase or initialize embedders")

    from agentflow_core.knowledge.knowledge_base import KnowledgeBase

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(fail_load_from_database))

    stats = await sync_system_kb_catalog(db, specs=[spec], tenant="contoso")

    assert stats["kbs_upserted"] == 1
    assert not any("kb_documents" in statement for statement, _params in db.session.executed)


async def test_reindex_system_kb_sources_is_explicit_effectful_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    db = _DB()
    source = tmp_path / "source.md"
    source.write_text("source content", encoding="utf-8")
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Source Playbook",
        description="Source-backed playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path=str(source),
        config={"source_type": "file"},
    )
    calls: list[str] = []

    async def sync_catalog(_db: Any, *, specs: list[SystemKBSpec] | None = None, tenant: str) -> dict[str, int]:
        calls.append(f"catalog:{len(specs or [])}")
        return {"kbs_upserted": len(specs or []), "kbs_deactivated": 0}

    class _FakeKB:
        _initialized = False
        _last_build_chunk_count: int | None = None

        async def adopt_tenant_embedding_model(self) -> None:
            return None

        async def initialize(self) -> None:
            calls.append("initialize")
            self._initialized = True

        async def replace_files(self, paths: list[str]) -> None:
            calls.append(f"replace_files:{paths}")
            self._last_build_chunk_count = 2

    async def load_from_database(kb_id: str, *, include_unavailable: bool, include_empty: bool):
        assert include_unavailable is True and include_empty is True
        calls.append(f"load:{kb_id}")
        return _FakeKB()

    from agentflow_core.knowledge.knowledge_base import KnowledgeBase
    import agentflow_core.knowledge.system_kbs as system_kbs_module

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(load_from_database))
    monkeypatch.setattr(system_kbs_module, "sync_system_kb_catalog", sync_catalog)

    stats = await reindex_system_kb_sources(db, specs=[spec], tenant="contoso")

    assert stats["source_kbs_total"] == 1
    assert stats["source_kbs_indexed"] == 1
    assert calls == [
        "catalog:1",
        "load:22222222-2222-2222-2222-222222222222",
        "initialize",
        f"replace_files:['{source}']",
    ]


async def test_reindex_system_kb_sources_aborts_when_catalog_sync_is_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentflow_core.knowledge.system_kbs as system_kbs_module

    monkeypatch.setattr(
        system_kbs_module,
        "sync_system_kb_catalog",
        AsyncMock(return_value={"skipped_locked": 1}),
    )

    with pytest.raises(RuntimeError, match="already running"):
        await reindex_system_kb_sources(_DB(), specs=[], tenant="contoso")


async def test_reindex_system_website_does_not_count_preserved_old_index_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Website Playbook",
        description="Website-backed playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path="https://example.com/playbook",
        config={"source_type": "website"},
    )

    class _FakeKB:
        _initialized = False
        _last_build_chunk_count: int | None = None

        async def adopt_tenant_embedding_model(self) -> None:
            return None

        async def initialize(self) -> None:
            self._initialized = True

        async def build_or_load(self, *, force_rebuild: bool = False) -> set[str]:
            assert force_rebuild is True
            return set()

    async def load_from_database(_kb_id: str, *, include_unavailable: bool, include_empty: bool) -> _FakeKB:
        assert include_unavailable is True and include_empty is True
        return _FakeKB()

    from agentflow_core.knowledge.knowledge_base import KnowledgeBase
    import agentflow_core.knowledge.system_kbs as system_kbs_module

    monkeypatch.setattr(KnowledgeBase, "load_from_database", staticmethod(load_from_database))
    monkeypatch.setattr(system_kbs_module, "sync_system_kb_catalog", AsyncMock(return_value={}))

    stats = await reindex_system_kb_sources(db, specs=[spec], tenant="contoso", force_rebuild=True)

    assert stats["source_kbs_indexed"] == 0
    assert stats["source_kbs_failed"] == 1
