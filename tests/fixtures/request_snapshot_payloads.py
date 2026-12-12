"""Whole-blob request snapshot payloads: the format the previous release enqueues."""

from __future__ import annotations

import base64
import gzip


def compress_b64(data: bytes) -> str:
    """gzip + base64, as a whole-blob payload carries each blob."""
    return base64.b64encode(gzip.compress(data, mtime=0)).decode("ascii")
