"""Synchronous text readers, executed within the bounded document worker for Core requests."""

import csv
import io
import json
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from framework.document_parsing.preview import (
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_ROWS,
    MAX_TEXT_LENGTH,
    _mark_preview_truncated,
    _preview_display_frame,
    _truncate_preview_cell,
    truncate_context_text,
)


def _drop_partial_utf8_tail(chunk: bytes) -> bytes:
    """Trim a trailing character that the byte bound cut in half."""
    for offset in range(1, min(4, len(chunk)) + 1):
        byte = chunk[-offset]
        if byte < 0x80:  # ASCII: the tail is already a complete character
            return chunk
        if byte >= 0xC0:  # Lead byte: keep it only when its whole character fits
            expected_length = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return chunk if expected_length == offset else chunk[:-offset]
    return chunk


_CSV_QUOTE = b'"'
_CSV_RECORD_PROBE = "\rx"


def _last_csv_record_end(chunk: bytes) -> tuple[int | None, bool]:
    """Return the offset just past the last complete record in ``chunk``, and whether ``chunk`` ends inside quotes.

    The standard reader follows the same quoting rules pandas does: a quote opens a quoted field only at the start of
    a field, and a record ends at an LF, CRLF or CR outside quotes. Latin-1 maps every byte to one character, so
    reader offsets are byte offsets; UTF-8 continuation bytes never equal a quote, delimiter or line break.

    ``chunk`` is a cut prefix, so a record ending at its last byte is ambiguous. Reading ``chunk`` followed by a CR
    and a probe value resolves it: a record ends inside ``chunk`` exactly when the reader finishes a row there, and
    ``chunk`` ends inside quotes exactly when the probe is absorbed into the field the cut landed in.
    """
    size = len(chunk)
    stream = io.StringIO(chunk.decode("latin1") + _CSV_RECORD_PROBE, newline="")
    record_end: int | None = None
    ends_outside_quotes = False
    for _row in csv.reader(stream):
        offset = stream.tell()
        if offset <= size:
            record_end = offset
        elif offset == size + 1:
            ends_outside_quotes = True
    return record_end, not ends_outside_quotes


def _read_bounded_preview_chunk(file_path: str) -> tuple[bytes, bool]:
    """Read at most ``MAX_PREVIEW_BYTES`` of ``file_path``, ending on a CSV record boundary.

    Returns the chunk and whether the file was cut short by the byte bound.
    """
    with open(file_path, "rb") as handle:
        chunk = handle.read(MAX_PREVIEW_BYTES + 1)

    if len(chunk) <= MAX_PREVIEW_BYTES:
        return chunk, False

    chunk = chunk[:MAX_PREVIEW_BYTES]
    # A byte cut lands mid-record, so drop the trailing partial record and the
    # last row is never silently malformed. A record ends at a newline outside
    # quotes: a quoted field may itself contain newlines, and cutting at one of
    # those leaves an unterminated quote pandas refuses to parse.
    record_end, cut_inside_quotes = _last_csv_record_end(chunk)
    if record_end is not None:
        return chunk[:record_end], True
    # No record boundary inside the budget: keep the chunk as the single row it
    # is, shed a split multi-byte character, and terminate the quoted field the
    # cut landed in so the row still parses.
    chunk = _drop_partial_utf8_tail(chunk)
    if cut_inside_quotes:
        chunk += _CSV_QUOTE
    return chunk, True


def _parse_text_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is None:
        raw_content = path.read_text(encoding="utf-8")
    else:
        with path.open(encoding="utf-8") as file:
            raw_content = file.read(max_length + 1)
    content = truncate_context_text(raw_content, max_length)
    word_count = len(content.split())

    return _mark_preview_truncated(
        {
            "text": content,
            "structured": None,
            "summary": f"Text file with {word_count:,} words",
        },
        max_length is not None and len(raw_content) > max_length,
    )


def _parse_json_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is not None:
        with path.open(encoding="utf-8") as file:
            raw_json = file.read(max_length + 1)
        if len(raw_json) > max_length:
            return _mark_preview_truncated(
                {
                    "text": f"JSON File: {path.name}\n\n{truncate_context_text(raw_json, max_length)}",
                    "summary": "JSON file (preview truncated)",
                },
                True,
            )
    else:
        raw_json = path.read_text(encoding="utf-8")

    data = json.loads(raw_json)

    formatted_json_text = json.dumps(data, indent=2, ensure_ascii=False)
    formatted_json = truncate_context_text(formatted_json_text, max_length)
    text = f"JSON File: {path.name}\n\n{formatted_json}"

    return _mark_preview_truncated(
        {"text": text, "summary": "JSON file"},
        max_length is not None and len(formatted_json_text) > max_length,
    )


def _extract_html_title(soup: BeautifulSoup) -> str | None:
    # Python 3.11.15+ treats ``<title>`` as RCDATA per CPython #137836, so the
    # stdlib html.parser hands BeautifulSoup the inner markup as one literal
    # NavigableString. Concatenating children with ``str(c)`` preserves raw
    # nested markup on old and new interpreters, then a second parse outside the
    # title context resolves nested tags uniformly.
    title_tag = soup.find("title")
    if not title_tag:
        return None

    raw_inner = "".join(str(c) for c in title_tag.children)
    inner_soup = BeautifulSoup(raw_inner, "html.parser")
    return " ".join(inner_soup.get_text(separator=" ").split()) or None


def _parse_html_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is None:
        raw_html = path.read_text(encoding="utf-8")
    else:
        with path.open(encoding="utf-8") as file:
            raw_html = file.read(max_length + 1)

    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "meta", "link", "noscript"]):
        tag.decompose()

    extracted_text = soup.get_text(separator=" ", strip=True)
    text = truncate_context_text(extracted_text, max_length)
    title = _extract_html_title(soup)

    summary = f"HTML file ({len(raw_html):,} bytes)"
    if title:
        summary = f"{summary}: {title}"

    return _mark_preview_truncated(
        {
            "text": text,
            "structured": {"title": title} if title else None,
            "summary": summary,
        },
        max_length is not None and (len(raw_html) > max_length or len(extracted_text) > max_length),
    )


def _parse_csv_file(file_path: str, *, full: bool) -> dict[str, Any]:
    import pandas as pd  # noqa: PLC0415  # LAYER-1: pandas loads only in the parser worker; text_readers is also imported in-process

    if full:
        return {
            "text": Path(file_path).read_text(encoding="utf-8"),
            "structured": None,
            "summary": "CSV file",
        }

    chunk, truncated_by_bytes = _read_bounded_preview_chunk(file_path)
    df = pd.read_csv(io.BytesIO(chunk), nrows=MAX_PREVIEW_ROWS + 1)
    schema = {col: str(dtype) for col, dtype in df.dtypes.items()}
    preview_df = df.head(MAX_PREVIEW_ROWS)
    markdown_table = _preview_display_frame(preview_df).to_markdown(index=False, tablefmt="grid")
    text_parts = [
        f"CSV File: {Path(file_path).name}",
        f"Preview rows: {len(preview_df):,}, Columns: {len(df.columns)}",
        "Schema:",
        *[f"- {_truncate_preview_cell(str(col))}: {dtype}" for col, dtype in schema.items()],
        "\nPreview:",
        markdown_table,
    ]
    raw_text = "\n".join(text_parts)
    text = truncate_context_text(raw_text)
    return _mark_preview_truncated(
        {
            "text": text,
            "structured": {
                "schema": schema,
                "row_count": len(preview_df),
                "column_count": len(df.columns),
            },
            "summary": f"CSV preview with up to {len(preview_df):,} rows, {len(df.columns)} columns",
        },
        truncated_by_bytes or len(df) > MAX_PREVIEW_ROWS or len(raw_text) > MAX_TEXT_LENGTH,
    )


def extract_website_links(soup: BeautifulSoup, base_url: str) -> list[str]:

    links: list[str] = []
    seen: set[str] = set()

    for link in soup.find_all("a", href=True):
        href = link.get("href")
        if not isinstance(href, str) or not href.strip():
            continue

        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        # Cloudflare decodes these email links inline; they are not crawlable content pages.
        if parsed.path == "/cdn-cgi/l/email-protection":
            continue
        clean_url = parsed._replace(fragment="", query="").geturl()
        if clean_url in seen:
            continue

        seen.add(clean_url)
        links.append(clean_url)

    return links


def read_website_html(file_path: str, *, base_url: str) -> dict:
    # html_text loads the host parser stack, which plain-text and CSV workers do not need.
    from framework.knowledge.sources.html_text import (  # noqa: PLC0415  # LAYER-1: website-only parser load
        extract_html_text,
    )

    content = Path(file_path).read_text(encoding="utf-8")
    soup = BeautifulSoup(content, "html.parser")
    links = extract_website_links(soup, base_url)
    title_tag = soup.find("title")
    description = soup.find("meta", attrs={"name": "description"})
    metadata = {
        "title": title_tag.get_text().strip() if title_tag else "",
        "description": description.get("content", "") if description else "",
        "_crawl_links": links,
    }
    return {"text": extract_html_text(soup), "metadata": metadata}
