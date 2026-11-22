"""Protect factual field discovery, scalar types, and empty/failure API contracts."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Request
import pytest

from app.endpoints.knowledge_bases import filter as endpoint
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit
KB_ID = "11111111-1111-1111-1111-111111111111"


@asynccontextmanager
async def _no_connection():
    yield None


def _patch_sample(monkeypatch, metadata) -> AsyncMock:
    sample = AsyncMock(return_value={KB_ID: list(metadata)})
    monkeypatch.setattr(endpoint, "tenant_asyncpg_connection", _no_connection)
    monkeypatch.setattr(endpoint, "sample_chunk_metadata", sample)
    return sample


async def schema(monkeypatch, metadata):
    kb = SimpleNamespace(id=KB_ID, name="Public source", enrichment_schema=None)
    _patch_sample(monkeypatch, metadata)
    monkeypatch.setattr(endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|metadata-reader"),
        email="reader@example.com",
        tenant_name="test-tenant",
    )
    result = await endpoint.get_kb_metadata_schema(
        http_request=Request({"type": "http", "headers": []}),
        knowledge_base_id=KB_ID,
        sample_size=100,
        current_user=user,
    )
    return result.model_dump(mode="json") if hasattr(result, "model_dump") else result


@pytest.mark.asyncio
async def test_scalar_values_are_typed_and_false_zero_remain_observed(monkeypatch):
    result = await schema(monkeypatch, [{"approved": False, "amount": 0}, {"approved": True, "amount": 3}])
    fields = {f["value"]: f for f in result["fields"]}
    assert fields["approved"]["type"] == "boolean"
    assert fields["approved"]["sample_values"] == [False, True]
    assert fields["amount"]["sample_values"] == [0, 3]
    assert all(type(value) is int for value in fields["amount"]["sample_values"])


@pytest.mark.asyncio
async def test_inference_is_order_independent_and_does_not_guess_dates_from_names(monkeypatch):
    docs = [
        {
            "candidate": "Active",
            "update_method": "Replace",
            "created_date": "2025-01-03",
            "date": "2024-01-01",
            "mixed": 0,
        },
        {
            "candidate": "Pending",
            "update_method": "Append",
            "created_date": "2025-01-04",
            "date": "2024-02-01",
            "mixed": "zero",
        },
    ]
    first = await schema(monkeypatch, docs)
    reverse = await schema(monkeypatch, list(reversed(docs)))
    assert first["fields"] == reverse["fields"]
    fields = {f["value"]: f for f in first["fields"]}
    assert fields["candidate"]["type"] == "select"
    assert fields["update_method"]["type"] == "select"
    assert fields["created_date"]["type"] == "date"
    assert fields["date"]["type"] == "date"
    assert fields["date"]["sample_values"] == ["2024-01-01", "2024-02-01"]
    assert fields["mixed"]["type"] == "unsupported"


@pytest.mark.asyncio
async def test_arbitrary_json_keys_are_available_but_reserved_names_are_not(monkeypatch):
    result = await schema(
        monkeypatch,
        [{"invoice.date": "2025-01-03", "1amount": 42, "approved status": True, "$reserved": "value"}],
    )
    fields = {field["value"]: field for field in result["fields"]}
    assert fields["invoice.date"]["type"] == "date"
    assert fields["1amount"]["type"] == "number"
    assert fields["approved status"]["type"] == "boolean"
    assert fields["$reserved"]["type"] == "unsupported"
    assert fields["$reserved"]["unsupported_reason"] == "This field name is not supported by metadata filters."


@pytest.mark.asyncio
async def test_date_controls_require_canonical_calendar_dates_without_truncation(monkeypatch):
    result = await schema(
        monkeypatch,
        [
            {
                "created_date": "2024-03-01T00:30:00",
                "modified_date": "2024-03-01T00:30:00+00:00",
                "date": "2024-02-30",
                "invoice_date": "2024-02-29",
            },
            {"created_date": "2024-03-01", "date": "2024-03-01", "invoice_date": "2024-03-01"},
        ],
    )
    fields = {field["value"]: field for field in result["fields"]}
    for key in ("created_date", "modified_date", "date"):
        assert fields[key]["type"] == "unsupported"
        assert fields[key]["unsupported_reason"] == "Date values are not consistently ISO calendar dates."
    assert fields["invoice_date"]["type"] == "date"
    assert fields["invoice_date"]["sample_values"] == ["2024-02-29", "2024-03-01"]


@pytest.mark.asyncio
async def test_high_cardinality_text_never_becomes_a_truncated_select(monkeypatch):
    values = [f"customer-{i:02d}" for i in range(25)]
    first = await schema(monkeypatch, [{"customer": v} for v in values])
    assert first["fields"][0]["type"] == "text"
    assert not first["fields"][0].get("possible_values")
    assert first["fields"] == (await schema(monkeypatch, [{"customer": v} for v in reversed(values)]))["fields"]


@pytest.mark.asyncio
async def test_empty_schema_retains_identity_and_explicit_sample_contract(monkeypatch):
    result = await schema(monkeypatch, [])
    assert result["fields"] == []
    assert result["total_documents_analyzed"] == 0
    assert result["analysis_metadata"]["kb_id"] == KB_ID
    assert result["analysis_metadata"]["sample_size"] == 100


@pytest.mark.asyncio
async def test_complex_and_array_values_are_not_silently_converted_to_strings(monkeypatch):
    result = await schema(
        monkeypatch, [{"flags": [False, 0, "approved"], "object": {"tag": "private"}, "constant": "pdf"}]
    )
    fields = {f["value"]: f for f in result["fields"]}
    assert fields["flags"]["type"] == "unsupported"
    assert fields["object"]["type"] == "unsupported"
    assert fields["constant"]["possible_values"] == ["pdf"]
    assert "unsupported_reason" in fields["flags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["not-a-uuid", " kb-id "])
async def test_metadata_route_rejects_malformed_ids_before_read(monkeypatch, bad_id):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    read = AsyncMock()
    monkeypatch.setattr(endpoint, "get_authorized_kb_from_database", read)
    app = FastAPI()
    app.include_router(endpoint.router)
    app.dependency_overrides[endpoint.get_current_user] = lambda: SimpleNamespace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/knowledge-bases/{bad_id}/metadata-schema")
    assert response.status_code == 422
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_metadata_route_propagates_access_denial_without_reading_chunks(monkeypatch):
    from fastapi import HTTPException

    denied = AsyncMock(side_effect=HTTPException(status_code=404, detail="Knowledge base not found"))
    monkeypatch.setattr(endpoint, "get_authorized_kb_from_database", denied)
    with pytest.raises(HTTPException) as error:
        await endpoint.get_kb_metadata_schema(
            http_request=Request({"type": "http", "headers": []}),
            knowledge_base_id=KB_ID,
            current_user=SimpleNamespace(),
            sample_size=100,
        )
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_metadata_sample_passes_signed_file_denials_to_storage(monkeypatch):
    kb = SimpleNamespace(id=KB_ID, name="Public source", enrichment_schema=None)
    sample = _patch_sample(monkeypatch, [])
    monkeypatch.setattr(endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(endpoint, "runtime_denied_managed_file_document_ids", lambda *_args, **_kwargs: ["denied-doc"])
    monkeypatch.setattr(endpoint, "runtime_denied_managed_file_names", lambda *_args: ["private.pdf"])
    await endpoint.get_kb_metadata_schema(
        http_request=Request({"type": "http", "headers": []}),
        knowledge_base_id=KB_ID,
        current_user=SimpleNamespace(),
        sample_size=100,
    )
    sample.assert_awaited_once_with(
        None, kb_ids=[KB_ID], denied_resource_ids=["denied-doc", "private.pdf"], sample_size=100
    )
