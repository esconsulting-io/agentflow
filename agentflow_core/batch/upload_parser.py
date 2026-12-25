"""Parsers for batch-upload files.

``parse_upload_file`` turns an uploaded file's text into batch items, parsing
exactly the format the caller declares and raising ``ValueError`` with a
user-facing message when the content does not match that format.
"""

import csv
import io
import json
from typing import Any, Literal, assert_never

UploadFileFormat = Literal["jsonl", "json", "csv", "tsv", "text"]

_JSON_TYPE_NAMES: dict[type, str] = {
    list: "array",
    str: "string",
    int: "number",
    float: "number",
    bool: "boolean",
    type(None): "null",
}


def _json_type_name(value: Any) -> str:
    return _JSON_TYPE_NAMES[type(value)]


def _parse_jsonl(content: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for line_number, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSONL line {line_number} is not valid JSON ({exc.msg}).") from exc
        if not isinstance(value, dict):
            raise ValueError(f"JSONL line {line_number} is a JSON {_json_type_name(value)}, not a JSON object.")
        items.append(value)
    return items


def _parse_json(text: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"File is not valid JSON ({exc.msg} at line {exc.lineno}, column {exc.colno}).") from exc
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, list):
        raise ValueError(
            f"A JSON file must contain an object or an array of objects, not a JSON {_json_type_name(value)}."
        )
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"JSON array item {index} is a JSON {_json_type_name(item)}, not a JSON object.")
    return value


def _parse_delimited(content: str, *, delimiter: str, label: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(content.strip("\r\n")), delimiter=delimiter, strict=True)
    try:
        header = reader.fieldnames
        if not header:
            raise ValueError(f"{label} file has no header row.")
        if any(not name.strip() for name in header):
            raise ValueError(f"{label} header has an empty column name.")
        duplicates = sorted({name for name in header if header.count(name) > 1})
        if duplicates:
            raise ValueError(f"{label} header repeats column name(s): {', '.join(duplicates)}.")
        items: list[dict[str, Any]] = []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(
                    f"{label} line {reader.line_num} has a different number of fields than the header "
                    f"({len(header)} columns)."
                )
            items.append(row)
    except csv.Error as exc:
        raise ValueError(f"{label} line {reader.line_num + 1} could not be parsed ({exc}).") from exc
    return items


def _parse_text(text: str) -> list[dict[str, Any]]:
    paragraphs = [part.strip() for part in text.split("\n\n") if part.strip()]
    if len(paragraphs) > 1:
        return [{"content": paragraph} for paragraph in paragraphs]
    return [{"content": line.strip()} for line in text.splitlines() if line.strip()]


def parse_upload_file(content: str, *, file_format: UploadFileFormat) -> list[dict[str, Any]]:
    """Parse an uploaded batch file in its declared format.

    - ``jsonl``: every non-blank line is one JSON object.
    - ``json``: an array of JSON objects, or a single object (one item).
    - ``csv`` / ``tsv``: a header row of unique, non-empty column names, then one
      item per row keyed by those names; every row has the header's field count.
      A header with no data rows yields no items.
    - ``text``: one ``{"content": ...}`` item per blank-line-separated paragraph,
      or per non-blank line when the text is a single paragraph.

    Empty or whitespace-only content yields no items in every format.

    Raises:
        ValueError: The content does not match ``file_format``; the message
            names the offending line or item and is safe to show to users.
    """
    text = content.strip()
    if not text:
        return []
    if file_format == "jsonl":
        return _parse_jsonl(content)
    if file_format == "json":
        return _parse_json(text)
    if file_format == "csv":
        return _parse_delimited(content, delimiter=",", label="CSV")
    if file_format == "tsv":
        return _parse_delimited(content, delimiter="\t", label="TSV")
    if file_format == "text":
        return _parse_text(text)
    assert_never(file_format)


__all__ = ["UploadFileFormat", "parse_upload_file"]
