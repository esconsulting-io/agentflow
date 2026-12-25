"""File pages apply visibility before limiting and remain stable across timestamp ties."""

import base64
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.knowledge_bases import files
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import KBDocumentModel, KnowledgeBaseModel
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.knowledge_bases import stored_config
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_document_pages_visibility_ties_and_cursor_validation(processing_tenant, monkeypatch):
    db = await get_database()
    kb_id = uuid4()
    document_ids = [f"{index:03}-{uuid4()}" for index in range(105)]
    timestamp = datetime(2026, 11, 27, 12)
    async with db.async_session_factory() as session, session.begin():
        session.add(KnowledgeBaseModel(id=kb_id, name=str(kb_id), config=stored_config()))
        await session.flush()
        session.add_all(
            [
                KBDocumentModel(
                    embedding_model=DEFAULT_EMBEDDING_MODEL,
                    id=str(uuid4()),
                    kb_id=kb_id,
                    document_id=document_id,
                    chunk_index=chunk,
                    content="indexed page",
                    source_file=f"/source/{document_id}.html",
                    s3_key=f"knowledge_bases/{kb_id}/{document_id}.html",
                    file_hash="pagehash",
                    chunk_metadata={"content_length": 12, "file_size": 12},
                    created_at=timestamp,
                    updated_at=timestamp,
                )
                for document_id in document_ids
                for chunk in range(2)
            ]
        )
    kb = SimpleNamespace(
        id=str(kb_id),
        source_type="website",
        vector_db=PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=str(kb_id)),
    )
    monkeypatch.setattr(files, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(files.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=str(uuid4()), tenant_name=processing_tenant)
    # Both qualified document and filename decisions must be pushed before LIMIT.
    principal = principal.model_copy(
        update={
            "runtime_provider": "owned-test-provider",
            "runtime_scope_path": (
                {"provider": "owned-test-provider", "scopeType": "account", "scopeId": "owned-account"},
            ),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "partitioned",
                            "resource_type": "managed_file",
                            "resource_id": resource_id,
                            "binding_action": "remove",
                            "enabled": False,
                            "binding_document": {},
                            "scope_type": "account",
                            "scope_id": "owned-account",
                        }
                        for resource_id in [f"{kb_id}/{document_ids[0]}", document_ids[1] + ".html"]
                    ]
                }
            },
        }
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    path = f"/api/v1/knowledge-bases/{kb_id}/files"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get(path)
        assert first.status_code == 200, first.text
        assert [doc["document_id"] for doc in first.json()] == document_ids[2:102]
        assert all(doc["chunk_count"] == 2 and doc["size_bytes"] == 12 for doc in first.json())
        canonical = f"/api/v1/knowledge-bases/{kb_id}/documents"
        page = await client.get(canonical)
        cursor = first.headers["x-next-cursor"]
        assert page.json() == {"items": first.json(), "next_cursor": cursor}
        assert base64.urlsafe_b64decode(cursor).decode() == document_ids[101]
        # Deleting the last document from page one does not invalidate the cursor.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.delete(KBDocumentModel).where(
                    KBDocumentModel.kb_id == kb_id, KBDocumentModel.document_id == document_ids[101]
                )
            )
        second = await client.get(path, params={"after": cursor})
        assert second.status_code == 200, second.text
        assert [doc["document_id"] for doc in second.json()] == document_ids[102:]
        assert "x-next-cursor" not in second.headers
        tail = await client.get(canonical, params={"cursor": cursor})
        assert tail.json() == {"items": second.json(), "next_cursor": None}
        for params in [
            {"limit": 0},
            {"limit": 501},
            {"after": " not-a-cursor "},
            {"after": base64.urlsafe_b64encode(b" padded").decode()},
        ]:
            bad = await client.get(path, params=params)
            assert bad.status_code == 422, bad.text
        # A larger explicitly requested page avoids extra calls for this entire KB.
        whole = await client.get(path, params={"limit": 500})
        assert len(whole.json()) == 102
        assert "x-next-cursor" not in whole.headers
