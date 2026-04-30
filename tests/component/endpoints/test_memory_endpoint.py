"""Tests for the /memory endpoint surface.

Covers list, get, put, and delete on the memory-block CRUD paths. Service-layer
behavior (CAS, size validation, prompt cache invalidation) is covered by
``tests/unit/framework/test_memory_service*.py`` — these tests only exercise
the HTTP surface.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import memory
from app.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(memory.router)
    app.dependency_overrides[memory.get_current_user] = current_user_dependency
    return app


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _make_block(block_type: str = "core", content: str = "- likes Python") -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=f"mem_{block_type}",
        subject_type="user",
        subject_id="auth0|user_test",
        owner_user_id="auth0|user_test",
        block_type=block_type,
        content=content,
        created_at=now,
        updated_at=now,
    )


def test_list_memory_blocks_returns_empty_list_for_new_user():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(memory, "list_memory_blocks_service", new=AsyncMock(return_value=[])):
        response = client.get("/memory/blocks")

    assert response.status_code == 200
    assert response.json() == []


def test_list_memory_blocks_returns_core_and_archival():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(
        memory,
        "list_memory_blocks_service",
        new=AsyncMock(return_value=[_make_block("core", "- core fact"), _make_block("archival", "- archival fact")]),
    ):
        response = client.get("/memory/blocks")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 2
    assert {b["block_type"] for b in payload} == {"core", "archival"}


def test_get_memory_block_404_for_missing_block():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "get_memory_block", new=AsyncMock(return_value=None)):
        response = client.get("/memory/blocks/core")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_get_memory_block_returns_content():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    block = _make_block("core", "- remembered fact")

    with patch.object(memory, "get_memory_block", new=AsyncMock(return_value=block)):
        response = client.get("/memory/blocks/core")

    assert response.status_code == 200
    payload = response.json()
    assert payload["block_type"] == "core"
    assert payload["content"] == "- remembered fact"
    assert payload["scope"] == "user"
    assert "updated_at" in payload
