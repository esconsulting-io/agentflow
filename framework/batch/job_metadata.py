"""Decoding of the stored ``batch_jobs.metadata`` column."""

from __future__ import annotations

import json
from typing import Any


def parse_metadata_dict(metadata: Any) -> dict[str, Any] | None:
    """Coerce a stored job-metadata column into a dict, or None if absent.

    Accepts either the already-decoded JSONB dict that PostgreSQL returns
    or a JSON string (e.g. from drivers/connectors that hand back raw
    text). Anything that isn't a JSON-encoded dict-shaped value becomes
    `None`. A malformed JSON string raises `json.JSONDecodeError` — that
    indicates corruption in the `batch_jobs.metadata` column and must
    surface loudly rather than be papered over.
    """
    if isinstance(metadata, str):
        if not metadata:
            return None
        metadata = json.loads(metadata)
    return metadata if isinstance(metadata, dict) else None
