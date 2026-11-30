"""Content-addressed diagnostic payloads for execution traces and conversation timeline reads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import gzip
import hashlib
import json
from typing import Any


@dataclass(frozen=True)
class EncodedTracePhasePayload:
    """A content-addressed compressed trace phase payload."""

    content_hash: bytes
    compressed_content: bytes
    byte_size: int


@dataclass(frozen=True)
class TracePhasePayloadWrite:
    """Payload to attach to a lightweight ``phase_*`` conversation part row."""

    part_id: str
    payload: dict[str, Any]
    created_at: datetime | None = None


def canonical_trace_phase_payload_bytes(payload: dict[str, Any]) -> bytes:
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("trace phase payload must be JSON-serializable") from exc


def encode_trace_phase_payload(payload: dict[str, Any]) -> EncodedTracePhasePayload:
    raw = canonical_trace_phase_payload_bytes(payload)
    return EncodedTracePhasePayload(
        content_hash=hashlib.sha256(raw).digest(),
        compressed_content=gzip.compress(raw, compresslevel=9, mtime=0),
        byte_size=len(raw),
    )


def decode_trace_phase_payload(compressed_content: bytes, content_hash: bytes) -> dict[str, Any]:
    raw = gzip.decompress(compressed_content)
    if hashlib.sha256(raw).digest() != content_hash:
        raise ValueError("trace phase payload hash mismatch")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("trace phase payload must decode to a JSON object")
    return payload
