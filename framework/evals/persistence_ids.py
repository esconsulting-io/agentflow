"""Stable identifiers and request fingerprints for evaluation writes."""

import hashlib
import json
from typing import Any
import uuid


def new_evaluation_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def evaluation_fingerprint(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
