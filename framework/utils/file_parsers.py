"""
File parsing utilities.

Supports parsing of JSONL, JSON, and CSV file formats for batch processing.
"""

from collections.abc import Sequence
import csv
import io
import json
import re
from typing import Any

_CSV_HEADER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_SINGLE_COLUMN_TEXT_HEADERS = {"body", "content", "input", "message", "prompt", "text"}


def _looks_like_csv_header(fieldnames: Sequence[str] | None) -> bool:
    if not fieldnames:
        return False
    if len(fieldnames) == 1:
        fieldname = fieldnames[0].strip().lower()
        return fieldnames[0] == fieldnames[0].strip() and fieldname in _SINGLE_COLUMN_TEXT_HEADERS
    return all(field == field.strip() and _CSV_HEADER_RE.fullmatch(field) for field in fieldnames)


def parse_upload_file(content: str) -> list[dict[str, Any]]:
    """
    Parse uploaded file content, attempting multiple formats.

    Tries formats in order:
    1. JSONL (newline-delimited JSON)
    2. JSON array
    3. CSV with headers

    Args:
        content: File content as string

    Returns:
        List of dictionaries representing items

    Raises:
        ValueError: If content cannot be parsed in any supported format
    """
    text = content.strip()

    if not text:
        return []

    items: list[dict[str, Any]] = []

    # Try JSONL (newline-delimited JSON)
    lines = text.splitlines()
    if len(lines) > 1:
        try:
            for line in lines:
                line = line.strip()
                if line:
                    parsed = json.loads(line)
                    # JSONL should have objects on each line, not arrays
                    if isinstance(parsed, dict):
                        items.append(parsed)
                    else:
                        # Not valid JSONL, try other formats
                        items.clear()
                        break
            if items:
                return items
        except json.JSONDecodeError:
            items.clear()

    # Try JSON array
    try:
        data = json.loads(text)
        if isinstance(data, list) and all(isinstance(item, dict) for item in data):
            return data
        # Single object - wrap in list
        if isinstance(data, dict):
            return [data]
    except json.JSONDecodeError:
        pass

    # Fallback to CSV
    try:
        reader = csv.DictReader(io.StringIO(text))
        items = list(reader)
        # Ensure we actually got valid CSV data
        looks_delimited = _looks_like_csv_header(reader.fieldnames) and (
            len(reader.fieldnames or []) == 1 or any(separator in lines[0] for separator in (",", "\t"))
        )
        if items and looks_delimited and all(isinstance(item, dict) for item in items):
            return items
    except (csv.Error, ValueError, TypeError, UnicodeDecodeError):
        pass

    # Plain text fallback: split paragraphs first, then lines.
    paragraphs = [part.strip() for part in text.split("\n\n") if part.strip()]
    if len(paragraphs) > 1:
        return [{"content": paragraph} for paragraph in paragraphs]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        return [{"content": line} for line in lines]

    # If we get here, parsing failed
    raise ValueError("Could not parse file. Supported formats: JSONL, JSON array, CSV with headers, or plain text.")


def parse_items_from_payload(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Validate and normalize items from parsed file.

    Args:
        raw_items: List of raw item dictionaries

    Returns:
        List of validated item dictionaries

    Note:
        This is a pass-through for now, but can add validation logic here.
    """
    return raw_items


__all__ = ["parse_upload_file", "parse_items_from_payload"]
