"""Unit tests for compressed Agent Lab trace phase payload helpers."""

from datetime import datetime
import gzip
import hashlib
from typing import Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.database import _conversation_parts_mixin as conversation_parts_mixin
from framework.database._conversation_parts_mixin import _ConversationPartsMixin
from framework.database.base import AGENT_TEXT_PART_TYPE, TRACE_PHASE_REQUEST_PART_TYPE, ConversationPartData
from framework.services.trace_phase_payloads import (
    TracePhasePayloadWrite,
    canonical_trace_phase_payload_bytes,
    decode_trace_phase_payload,
    encode_trace_phase_payload,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeMappings:
        return _FakeMappings(self._rows)


class _FakeSession:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        self.params = params
        return _FakeResult(self._rows)


class _FakeScalarResult:
    def __init__(self, value: Any | None = None, row: dict[str, Any] | None = None) -> None:
        self._value = value
        self._row = row

    def scalar_one_or_none(self) -> Any | None:
        return self._value

    def mappings(self) -> "_FakeScalarResult":
        return self

    def one(self) -> dict[str, Any]:
        if self._row is None:
            raise AssertionError("fake result row was not configured")
        return self._row


class _NestedSession:
    def __init__(self) -> None:
        self.begin_nested_calls = 0

    def begin_nested(self) -> "_NestedSession":
        self.begin_nested_calls += 1
        return self

    async def __aenter__(self) -> "_NestedSession":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _HashCollisionSession(_NestedSession):
    def __init__(self) -> None:
        super().__init__()
        self.statement_count = 0

    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeScalarResult:
        self.statement_count += 1
        if self.statement_count == 1:
            return _FakeScalarResult(value=None)
        if self.statement_count == 2:
            return _FakeScalarResult(row={"content": b"different compressed content", "byte_size": 28})
        raise AssertionError(f"unexpected statement after collision detection: {statement}")


class _RecordingUpsertSession(_NestedSession):
    def __init__(self) -> None:
        super().__init__()
        self.statements: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeScalarResult:
        self.statements.append(str(statement))
        self.params.append(params)
        if len(self.statements) == 1:
            return _FakeScalarResult(value=params["hash"])
        return _FakeScalarResult()


class _CommittingUpsertSession(_RecordingUpsertSession):
    def __init__(self) -> None:
        super().__init__()
        self.committed = False

    async def __aenter__(self) -> "_CommittingUpsertSession":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def commit(self) -> None:
        self.committed = True


class _FailingUpsertSession(_RecordingUpsertSession):
    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeScalarResult:
        raise SQLAlchemyError("sidecar write unavailable")


class _FailingLookupSession:
    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        raise SQLAlchemyError("sidecar lookup unavailable")


class _UnexpectedLookupSession:
    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        raise AssertionError("trace phase payload lookup should not run without phase parts")


def test_trace_phase_payload_encoding_is_content_addressed_and_deterministic():
    payload_a = {"input_data": {"b": 2, "a": 1}}
    payload_b = {"input_data": {"a": 1, "b": 2}}

    encoded_a = encode_trace_phase_payload(payload_a)
    encoded_b = encode_trace_phase_payload(payload_b)

    assert encoded_a.content_hash == encoded_b.content_hash
    assert encoded_a.compressed_content == encoded_b.compressed_content
    assert encoded_a.byte_size == len(canonical_trace_phase_payload_bytes(payload_a))
    assert gzip.decompress(encoded_a.compressed_content) == canonical_trace_phase_payload_bytes(payload_b)
    assert decode_trace_phase_payload(encoded_a.compressed_content, encoded_a.content_hash) == payload_b


def test_trace_phase_payload_decoder_rejects_hash_mismatch():
    encoded = encode_trace_phase_payload({"input_data": {"scope": "root"}})

    with pytest.raises(ValueError, match="trace phase payload hash mismatch"):
        decode_trace_phase_payload(encoded.compressed_content, b"0" * 32)


def test_trace_phase_payload_decoder_requires_json_object():
    raw = b"[]"
    with pytest.raises(ValueError, match="trace phase payload must decode to a JSON object"):
        decode_trace_phase_payload(gzip.compress(raw, mtime=0), hashlib.sha256(raw).digest())


def test_trace_phase_payload_encoder_rejects_non_json_serializable_payload():
    with pytest.raises(ValueError, match="trace phase payload must be JSON-serializable"):
        encode_trace_phase_payload({"input_data": {"bad": {1, 2, 3}}})


@pytest.mark.asyncio
async def test_conversation_part_hydration_restores_trace_phase_payloads():
    encoded = encode_trace_phase_payload({"input_data": {"scope": "root"}})
    session = _FakeSession(
        [{"part_id": "phase-1", "content_hash": encoded.content_hash, "content": encoded.compressed_content}]
    )
    phase_part = ConversationPartData(
        id="phase-1",
        conversation_id="conv-1",
        part_type=TRACE_PHASE_REQUEST_PART_TYPE,
        seq=1,
    )
    text_part = ConversationPartData(
        id="text-1",
        conversation_id="conv-1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=2,
        content="done",
    )

    hydrated = await _ConversationPartsMixin()._hydrate_trace_phase_payloads(session, [phase_part, text_part])

    assert session.params == {"part_ids": ["phase-1"]}
    assert hydrated[0].input_data == {"scope": "root"}
    assert hydrated[1] == text_part


@pytest.mark.asyncio
async def test_conversation_part_hydration_skips_lookup_without_phase_parts():
    text_part = ConversationPartData(
        id="text-1",
        conversation_id="conv-1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=1,
        content="done",
    )

    hydrated = await _ConversationPartsMixin()._hydrate_trace_phase_payloads(_UnexpectedLookupSession(), [text_part])

    assert hydrated == [text_part]


@pytest.mark.asyncio
async def test_conversation_part_hydration_returns_unhydrated_parts_when_sidecar_lookup_fails(monkeypatch):
    warnings: list[dict[str, Any]] = []

    def _warning(*_args: Any, **kwargs: Any) -> None:
        warnings.append(kwargs)

    monkeypatch.setattr(conversation_parts_mixin.logger, "warning", _warning)
    phase_part = ConversationPartData(
        id="phase-1",
        conversation_id="conv-1",
        part_type=TRACE_PHASE_REQUEST_PART_TYPE,
        seq=1,
    )

    hydrated = await _ConversationPartsMixin()._hydrate_trace_phase_payloads(_FailingLookupSession(), [phase_part])

    assert hydrated == [phase_part]
    assert warnings == [
        {
            "event": "trace_phase_payload.lookup_failed",
            "data": {"part_ids": ["phase-1"], "error": "sidecar lookup unavailable"},
        }
    ]


@pytest.mark.asyncio
async def test_trace_phase_blob_insert_rejects_hash_collision():
    session = _HashCollisionSession()

    with pytest.raises(ValueError, match="trace phase payload hash collision detected"):
        await _ConversationPartsMixin()._upsert_trace_phase_payloads_in_session(
            session,
            [TracePhasePayloadWrite(part_id="phase-1", payload={"input_data": {"scope": "root"}})],
        )

    assert session.begin_nested_calls == 1
    assert session.statement_count == 2


@pytest.mark.asyncio
async def test_trace_phase_payload_upsert_rejects_non_json_serializable_payload_before_db_write():
    session = _RecordingUpsertSession()

    with pytest.raises(ValueError, match="trace phase payload must be JSON-serializable"):
        await _ConversationPartsMixin()._upsert_trace_phase_payloads_in_session(
            session,
            [TracePhasePayloadWrite(part_id="phase-1", payload={"input_data": {"bad": {1, 2, 3}}})],
        )

    assert session.begin_nested_calls == 1
    assert session.statements == []


@pytest.mark.asyncio
async def test_trace_phase_payload_upsert_uses_fixed_payload_insert_sql_for_created_at_shapes():
    with_created_at = _RecordingUpsertSession()
    await _ConversationPartsMixin()._upsert_trace_phase_payloads_in_session(
        with_created_at,
        [
            TracePhasePayloadWrite(
                part_id="phase-1", payload={"input_data": {"scope": "root"}}, created_at=datetime.utcnow()
            )
        ],
    )

    without_created_at = _RecordingUpsertSession()
    await _ConversationPartsMixin()._upsert_trace_phase_payloads_in_session(
        without_created_at,
        [TracePhasePayloadWrite(part_id="phase-2", payload={"input_data": {"scope": "root"}})],
    )

    assert (
        "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash, created_at)"
        in with_created_at.statements[1]
    )
    assert "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash)" in without_created_at.statements[1]
    assert with_created_at.begin_nested_calls == 1
    assert without_created_at.begin_nested_calls == 1


@pytest.mark.asyncio
async def test_trace_phase_payload_upsert_commits_owned_session():
    session = _CommittingUpsertSession()
    mixin = _ConversationPartsMixin()
    mixin.async_session_factory = lambda: session  # type: ignore[attr-defined]

    await mixin.upsert_trace_phase_payloads(
        [TracePhasePayloadWrite(part_id="phase-1", payload={"input_data": {"scope": "root"}})]
    )

    assert session.begin_nested_calls == 1
    assert session.committed is True


@pytest.mark.asyncio
async def test_trace_phase_payload_upsert_with_supplied_session_propagates_sqlalchemy_error(monkeypatch):
    errors: list[str] = []

    def _error(message: str, **_kwargs: Any) -> None:
        errors.append(message)

    monkeypatch.setattr(conversation_parts_mixin.logger, "error", _error)
    session = _FailingUpsertSession()

    with pytest.raises(SQLAlchemyError, match="sidecar write unavailable"):
        await _ConversationPartsMixin().upsert_trace_phase_payloads(
            [TracePhasePayloadWrite(part_id="phase-1", payload={"input_data": {"scope": "root"}})],
            session=session,
        )

    assert session.begin_nested_calls == 1
    assert errors == []
