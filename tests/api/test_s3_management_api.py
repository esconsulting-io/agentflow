#!/usr/bin/env python3
"""Deterministic ASGI coverage for S3 management endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import s3_management as s3_management_endpoints
from framework.middleware.auth0_middleware import Auth0User, get_current_user

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.fixture
async def api_client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def s3_harness(monkeypatch):
    state: dict[str, Any] = {
        "list_files_map": {},
        "list_files_errors": {},
        "list_calls": [],
        "upload_calls": [],
        "metadata_map": {},
        "file_exists_default": False,
        "file_exists_map": {},
        "file_exists_calls": [],
        "delete_results_default": True,
        "delete_results_map": {},
        "delete_calls": [],
        "generate_url_calls": [],
        "service_tenants": [],
    }

    previous_user_override = app.dependency_overrides.get(get_current_user)

    async def _current_user() -> Auth0User:
        return Auth0User(
            auth0_user_id="auth0|s3-test-user",
            email="s3.tester@example.com",
            tenant_name="test-tenant",
            name="S3 Tester",
        )

    class _FakeS3Service:
        bucket_name = "test-bucket"
        aws_region = "us-east-1"

        def __init__(self, tenant: str) -> None:
            self.tenant = tenant

        async def list_files(self, prefix: str = "", max_keys: int = 1000):
            state["list_calls"].append({"prefix": prefix, "max_keys": max_keys})
            error = state["list_files_errors"].get(prefix)
            if error is not None:
                raise error
            files = list(state["list_files_map"].get(prefix, []))
            return files[:max_keys]

        async def upload_file(
            self,
            temp_file_path: str,
            file_type: str,
            *path_parts: str,
            metadata: dict[str, str] | None = None,
        ) -> str:
            parts = list(path_parts)
            filename = parts[-1] if parts else "uploaded.bin"
            subpath = "/".join(parts[:-1]) if len(parts) > 1 else ""
            key = f"{file_type}/{subpath}/{filename}" if subpath else f"{file_type}/{filename}"
            state["upload_calls"].append(
                {
                    "temp_file_path": temp_file_path,
                    "file_type": file_type,
                    "path_parts": parts,
                    "metadata": metadata or {},
                    "key": key,
                }
            )
            return key

        async def get_file_metadata(self, key: str) -> dict[str, Any]:
            return state["metadata_map"].get(key, {"size": 0, "content_type": "application/octet-stream"})

        async def file_exists(self, key: str) -> bool:
            state["file_exists_calls"].append(key)
            return bool(state["file_exists_map"].get(key, state["file_exists_default"]))

        async def delete_file(self, key: str) -> bool:
            state["delete_calls"].append(key)
            return bool(state["delete_results_map"].get(key, state["delete_results_default"]))

        def generate_presigned_url(self, file_key: str, expiration: int = 3600) -> str:
            state["generate_url_calls"].append({"file_key": file_key, "expiration": expiration})
            return f"https://example.test/{file_key}?expires={expiration}"

    def _get_s3_service(tenant_name: str):
        state["service_tenants"].append(tenant_name)
        return _FakeS3Service(tenant_name)

    app.dependency_overrides[get_current_user] = _current_user
    monkeypatch.setattr(s3_management_endpoints, "get_s3_service", _get_s3_service)

    try:
        yield state
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override


async def test_get_s3_status_success(api_client: AsyncClient, s3_harness):
    s3_harness["list_files_map"][""] = []

    response = await api_client.get("/api/v1/s3/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["s3_available"] is True
    assert payload["bucket"] == "test-bucket"
    assert payload["tenant"] == "test-tenant"
    assert payload["region"] == "us-east-1"


async def test_get_s3_status_handles_connection_errors(api_client: AsyncClient, s3_harness):
    s3_harness["list_files_errors"][""] = OSError("status boom")

    response = await api_client.get("/api/v1/s3/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["s3_available"] is False
    assert payload["bucket"] is None
    assert "status boom" in payload["message"]


async def test_list_s3_files_applies_prefix_and_transforms_payload(api_client: AsyncClient, s3_harness):
    s3_harness["list_files_map"]["attachments/reports"] = [
        {
            "key": "attachments/reports/alpha.txt",
            "size": 1048576,
            "last_modified": "2026-04-10T12:00:00Z",
            "etag": "etag-alpha",
        }
    ]

    response = await api_client.get(
        "/api/v1/s3/files",
        params={"file_type": "attachments", "prefix": "reports", "max_files": 10},
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["key"] == "attachments/reports/alpha.txt"
    assert payload[0]["size"] == 1048576
    assert payload[0]["size_mb"] == pytest.approx(1.0)
    assert s3_harness["list_calls"] == [{"prefix": "attachments/reports", "max_keys": 10}]


async def test_list_s3_files_invalid_file_type_is_reported(api_client: AsyncClient, s3_harness):
    response = await api_client.get("/api/v1/s3/files", params={"file_type": "invalid-type"})

    assert response.status_code == 400
    assert "Invalid file_type" in response.json()["detail"]


async def test_get_s3_bucket_stats_aggregates_categories(api_client: AsyncClient, s3_harness):
    s3_harness["list_files_map"]["attachments/"] = [
        {"key": "attachments/a.txt", "size": 10, "last_modified": "2026-04-10T12:00:00Z", "etag": "a"}
    ]
    s3_harness["list_files_map"]["knowledge_bases/"] = [
        {"key": "knowledge_bases/b.txt", "size": 20, "last_modified": "2026-04-10T12:00:00Z", "etag": "b"}
    ]
    s3_harness["list_files_map"]["query_results/"] = [
        {"key": "query_results/c.txt", "size": 30, "last_modified": "2026-04-10T12:00:00Z", "etag": "c"}
    ]
    s3_harness["list_files_map"]["temp/"] = [
        {"key": "temp/d.txt", "size": 40, "last_modified": "2026-04-10T12:00:00Z", "etag": "d"}
    ]

    response = await api_client.get("/api/v1/s3/stats")

    assert response.status_code == 200
    payload = response.json()
    assert payload["attachments_count"] == 1
    assert payload["knowledge_bases_count"] == 1
    assert payload["query_results_count"] == 1
    assert payload["temp_files_count"] == 1
    assert payload["total_files"] == 4
    assert payload["total_size_bytes"] == 100


async def test_upload_file_to_s3_success(api_client: AsyncClient, s3_harness):
    expected_key = "attachments/customer/reports/upload.txt"
    s3_harness["metadata_map"][expected_key] = {"size": 11, "content_type": "text/plain"}

    response = await api_client.post(
        "/api/v1/s3/upload",
        data={"file_type": "attachments", "path_components": "customer/reports"},
        files={"file": ("upload.txt", b"hello world", "text/plain")},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["s3_key"] == expected_key
    assert payload["size"] == 11
    assert payload["content_type"] == "text/plain"

    assert len(s3_harness["upload_calls"]) == 1
    upload_call = s3_harness["upload_calls"][0]
    assert upload_call["file_type"] == "attachments"
    assert upload_call["path_parts"] == ["customer", "reports", "upload.txt"]
    assert upload_call["metadata"]["upload_method"] == "direct_s3_upload"


async def test_upload_file_to_s3_invalid_type_is_rejected(api_client: AsyncClient, s3_harness):
    response = await api_client.post(
        "/api/v1/s3/upload",
        data={"file_type": "invalid", "path_components": "tmp"},
        files={"file": ("upload.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 400
    assert "Invalid file_type" in response.json()["detail"]


async def test_delete_s3_file_success(api_client: AsyncClient, s3_harness):
    file_key = "attachments/path/to-delete.txt"
    s3_harness["file_exists_map"][file_key] = True
    s3_harness["delete_results_map"][file_key] = True

    response = await api_client.delete(f"/api/v1/s3/file/{file_key}")

    assert response.status_code == 200
    assert response.json()["message"] == f"File deleted successfully: {file_key}"
    assert s3_harness["delete_calls"] == [file_key]


async def test_delete_s3_file_missing_is_reported(api_client: AsyncClient, s3_harness):
    response = await api_client.delete("/api/v1/s3/file/attachments/missing.txt")

    assert response.status_code == 404
    assert "File not found: attachments/missing.txt" in response.json()["detail"]


async def test_get_s3_download_url_success(api_client: AsyncClient, s3_harness):
    file_key = "attachments/download.txt"
    s3_harness["file_exists_map"][file_key] = True

    response = await api_client.get(f"/api/v1/s3/download/{file_key}", params={"expiration": 900})

    assert response.status_code == 200
    payload = response.json()
    assert payload["file_key"] == file_key
    assert payload["expires_in"] == 900
    assert payload["download_url"] == "https://example.test/attachments/download.txt?expires=900"
    assert s3_harness["generate_url_calls"] == [{"file_key": file_key, "expiration": 900}]


async def test_get_s3_download_url_missing_file_is_reported(api_client: AsyncClient, s3_harness):
    response = await api_client.get("/api/v1/s3/download/attachments/missing.txt")

    assert response.status_code == 404
    assert "File not found: attachments/missing.txt" in response.json()["detail"]


async def test_cleanup_temp_files_deletes_only_old_entries(api_client: AsyncClient, s3_harness):
    old_time = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat().replace("+00:00", "Z")
    new_time = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    s3_harness["list_files_map"]["temp/"] = [
        {"key": "temp/old.tmp", "size": 1, "last_modified": old_time, "etag": "old"},
        {"key": "temp/new.tmp", "size": 1, "last_modified": new_time, "etag": "new"},
    ]
    s3_harness["delete_results_map"]["temp/old.tmp"] = True

    response = await api_client.post("/api/v1/s3/cleanup-temp", params={"older_than_hours": 24})

    assert response.status_code == 200
    payload = response.json()
    assert payload["files_deleted"] == 1
    assert payload["total_temp_files"] == 2
    assert payload["deleted_files"] == ["temp/old.tmp"]
    assert s3_harness["delete_calls"] == ["temp/old.tmp"]
