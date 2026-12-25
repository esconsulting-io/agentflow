"""Data-only native-parser messages, preserving metadata dates and tuples without pickle."""

import base64
from datetime import date, datetime
from typing import Any

MAX_NATIVE_MESSAGE_BYTES = 64 * 1024 * 1024
MAX_NATIVE_BINARY_BYTES = 128 * 1024 * 1024
# Cached slide decoding carries an eight-byte manifest length and the original archive's 32-byte checksum.
SLIDE_DECODE_HEADER_BYTES = 40
MAX_NATIVE_SLIDE_DECODE_BYTES = MAX_NATIVE_BINARY_BYTES + SLIDE_DECODE_HEADER_BYTES


def encode_result(value: Any) -> list:
    if isinstance(value, bytes):
        return ["bytes", base64.b64encode(value).decode("ascii")]
    if value is None or type(value) in (str, int, float, bool):
        return ["scalar", value]
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, dict):
        return ["dict", [[encode_result(key), encode_result(item)] for key, item in value.items()]]
    if isinstance(value, (list, tuple)):
        return ["tuple" if isinstance(value, tuple) else "list", [encode_result(item) for item in value]]
    raise TypeError(f"Unsupported parser metadata type: {type(value).__name__}")


def decode_result(node: Any) -> Any:
    if not isinstance(node, list) or len(node) != 2:
        raise ValueError("Invalid parser result")
    kind, value = node
    if kind == "bytes" and isinstance(value, str):
        return base64.b64decode(value, validate=True)
    if kind == "scalar" and (value is None or type(value) in (str, int, float, bool)):
        return value
    if kind == "datetime" and isinstance(value, str):
        return datetime.fromisoformat(value)
    if kind == "date" and isinstance(value, str):
        return date.fromisoformat(value)
    if kind == "dict" and isinstance(value, list):
        return {decode_result(key): decode_result(item) for key, item in value}
    if kind in ("list", "tuple") and isinstance(value, list):
        values = [decode_result(item) for item in value]
        return tuple(values) if kind == "tuple" else values
    raise ValueError("Invalid parser result")
