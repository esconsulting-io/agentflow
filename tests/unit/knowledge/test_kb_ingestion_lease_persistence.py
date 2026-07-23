from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from framework.knowledge import kb_persistence

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Result:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def scalar_one_or_none(self) -> str | None:
        return self.value


class _Session:
    def __init__(self, value: str | None = "kb-1") -> None:
        self.value = value
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.commit_count = 0

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        self.calls.append((" ".join(str(statement).split()), params))
        return _Result(self.value)

    async def commit(self) -> None:
        self.commit_count += 1


def _install_session(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    monkeypatch.setattr("framework.database.connection.get_async_session", lambda: session)


@pytest.mark.asyncio
async def test_processing_heartbeat_only_renews_the_active_provisional_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    _install_session(monkeypatch, session)

    assert await kb_persistence.touch_website_processing_heartbeat("kb-1") is True

    sql, params = session.calls[0]
    assert "is_active = false" in sql
    assert "processing_status' = 'processing'" in sql
    assert "RETURNING id" in sql
    assert params == {"kb_id": "kb-1"}
    assert session.commit_count == 1


@pytest.mark.asyncio
async def test_processing_start_is_fenced_from_queued_with_atomic_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    _install_session(monkeypatch, session)

    assert await kb_persistence.start_provisional_website_ingestion("kb-1") is True

    sql, params = session.calls[0]
    assert "processing_status' = 'queued'" in sql
    assert "provisional_publication_protocol" in sql
    assert "processing" in sql
    assert params == {
        "kb_id": "kb-1",
        "required_protocol": kb_persistence.WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
    }


@pytest.mark.asyncio
async def test_reaper_claim_is_compare_and_set_against_observed_status_and_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    session = _Session()
    _install_session(monkeypatch, session)

    claimed = await kb_persistence.claim_stale_provisional_website_ingestion(
        "kb-1",
        expected_status="processing",
        expected_updated_at=observed_at,
    )

    assert claimed is True
    sql, params = session.calls[0]
    assert "updated_at = :expected_updated_at" in sql
    assert "processing_status' = :expected_status" in sql
    assert "cleanup_pending" in sql
    assert params == {
        "kb_id": "kb-1",
        "expected_status": "processing",
        "expected_updated_at": observed_at,
    }


@pytest.mark.asyncio
async def test_recovery_publication_requires_same_fence_and_persisted_documents_without_gating_on_main_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    session = _Session()
    _install_session(monkeypatch, session)

    published = await kb_persistence.publish_provisional_website_ingestion(
        "kb-1",
        expected_status="publish_pending",
        expected_updated_at=observed_at,
        required_protocol=kb_persistence.WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
    )

    assert published is True
    sql, params = session.calls[0]
    assert "is_active = true" in sql
    assert "updated_at = CAST(:expected_updated_at AS timestamptz)" in sql
    assert "provisional_publication_protocol" in sql
    assert "EXISTS ( SELECT 1 FROM kb_documents" in sql
    assert "INSERT INTO agent_knowledge_bases" in sql
    assert "name = 'MainAgent'" in sql
    assert "AND EXISTS (SELECT 1 FROM main_agent)" not in sql
    assert "LEFT JOIN assigned ON assigned.knowledge_base_id = activated.id" in sql
    assert "completed" in sql
    assert params["expected_status"] == "publish_pending"
    assert params["required_protocol"] == kb_persistence.WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL
