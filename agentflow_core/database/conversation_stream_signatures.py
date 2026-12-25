"""Shared signatures for durable conversation stream change detection."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from agentflow_core.database.base import (
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
)


def pending_execution_signature(parts: list[Any]) -> str | None:
    pending = list(parts)
    if not pending:
        return None

    def sort_key(part: Any) -> tuple[bool, int, str]:
        seq = part.seq
        return (seq is None, seq if seq is not None else 0, str(part.id))

    rows = []
    for part in sorted(pending, key=sort_key):
        seq = part.seq
        output_data = part.output_data
        output_signature = (
            "" if output_data is None else json.dumps(output_data, sort_keys=True, separators=(",", ":"), default=str)
        )
        rows.append(
            CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR.join(
                [
                    str(part.id),
                    "" if seq is None else str(seq),
                    str(part.status or ""),
                    output_signature,
                ]
            )
        )
    signature_payload = CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR.join(rows)
    return hashlib.md5(signature_payload.encode("utf-8"), usedforsecurity=False).hexdigest()
