"""Shared bounded preview rendering, independent of attachment runtime services."""

from typing import Any

# Configuration constants
MAX_PREVIEW_ROWS = 10
MAX_TEXT_LENGTH = 100_000

# Byte-domain twin of ``MAX_TEXT_LENGTH``. ``TextParser``, ``JSONParser``, and
# ``HTMLParser`` bound a preview by reading at most ``max_length`` characters
# before doing any work. The tabular parsers cannot express that bound in rows:
# a file with no row boundary is a single row of whatever size it happens to
# be, so a row limit reads all of it. They bound the read in bytes instead.
MAX_PREVIEW_BYTES = MAX_TEXT_LENGTH

# Rendered width of one preview cell. Table rendering pads every line to the
# widest cell in its column, so a single wide cell inflates the whole table by
# roughly its own width times the row count.
MAX_PREVIEW_CELL_CHARS = 200

# Columns pulled into a spreadsheet preview. Rows are bounded by
# ``MAX_PREVIEW_ROWS``; a worksheet is bounded in the other dimension too so a
# small, highly compressible workbook cannot materialize a frame orders of
# magnitude larger than the upload it came from.
MAX_PREVIEW_COLUMNS = 50


def truncate_context_text(text: str, max_length: int | None = MAX_TEXT_LENGTH) -> str:
    """Cut ``text`` to ``max_length`` characters with a visible marker; ``None`` keeps it whole."""
    if max_length is None or len(text) <= max_length:
        return text
    return text[:max_length] + "\n[... content truncated ...]"


def _mark_preview_truncated(result: dict[str, Any], truncated: bool) -> dict[str, Any]:
    if truncated:
        result["content_preview_truncated"] = True
    return result


def _truncate_preview_cell(value: Any) -> Any:
    """Bound one rendered cell so a wide value cannot inflate an entire table."""
    if not isinstance(value, str) or len(value) <= MAX_PREVIEW_CELL_CHARS:
        return value
    return value[:MAX_PREVIEW_CELL_CHARS] + "[...]"


def _preview_display_frame(frame: Any) -> Any:
    """Return ``frame`` with every rendered value and header bounded in width.

    Only the rendering is bounded; the caller keeps the original frame for the
    schema and the counts it reports.
    """
    display_frame = frame.map(_truncate_preview_cell)
    display_frame.columns = [_truncate_preview_cell(str(column)) for column in frame.columns]
    return display_frame
