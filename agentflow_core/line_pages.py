"""Line-addressed pages of extracted text, shared by the attachment and knowledge-base readers.

Text is split into lines; a line longer than ``MAX_PAGE_LINE_CHARS`` becomes several consecutive numbered lines, so
every line fits well inside a page and line numbers count those pieces. A page is the lines from ``start_line``
(1-based), at most ``max_lines`` of them (0 means no line limit), cut to the whole lines whose numbered rendering
fits ``READ_PAGE_CHARS``. The rendered page carries ``Next: start_line=K`` before the ``Lines`` range when more
remains, and repeats it as the last line so a later preview keeps the continuation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from agentflow_core.exceptions import ToolError

# Readers page their source in windows of at most this many characters (about 8k tokens of prose).
READ_PAGE_CHARS = 32_000

MAX_PAGE_LINE_CHARS = 1024
MAX_PAGE_LINES = 10_000
START_LINE_MAX = 2_147_483_647

LINE_PAGE_CONTRACT = (
    "Returns one page: a header with 'Lines: a-b of N' and, when more remains, 'Next: start_line=K', then the "
    "numbered lines (line number, a tab, the text); call again with that start_line to continue. Line numbers are "
    f"not part of the text: never copy them into old_text. A line longer than {MAX_PAGE_LINE_CHARS:,} characters is "
    "split into consecutive numbered lines. max_lines=0 (default) returns as many whole lines as fit one page. A "
    "start_line past the end is a VALIDATION_ERROR that states the valid range. An empty text shows 'Lines: none "
    "(empty)'."
)

StartLine = Annotated[
    int,
    Field(
        ge=1,
        le=START_LINE_MAX,
        description="First line to read, 1-based (default 1); to continue, pass the Next start_line from the header.",
    ),
]
MaxLines = Annotated[
    int,
    Field(
        ge=0,
        le=MAX_PAGE_LINES,
        description=f"Most lines to return, 0-{MAX_PAGE_LINES:,}; 0 (default) returns as many whole lines as fit one "
        "page.",
    ),
]


@dataclass(frozen=True, slots=True)
class LinePage:
    """The numbered lines of one page and where they sit in the whole text."""

    start_line: int
    lines: list[str]
    total_lines: int

    @property
    def end_line(self) -> int:
        return self.start_line + len(self.lines) - 1

    @property
    def next_start_line(self) -> int | None:
        return self.end_line + 1 if self.end_line < self.total_lines else None


def split_page_lines(text: str) -> list[str]:
    """Split text into page lines, cutting each line longer than ``MAX_PAGE_LINE_CHARS`` into consecutive pieces."""
    return [
        line[start : start + MAX_PAGE_LINE_CHARS] if line else line
        for line in text.splitlines()
        for start in range(0, max(len(line), 1), MAX_PAGE_LINE_CHARS)
    ]


def _numbered(line_number: int, line: str, width: int) -> str:
    return f"{line_number:>{width}}\t{line}"


def select_line_page(lines: list[str], *, start_line: int, max_lines: int, tool_name: str, noun: str) -> LinePage:
    """Return the page of ``lines`` that starts at ``start_line``.

    Raises:
        ToolError: ``start_line`` is past the last line (``VALIDATION_ERROR`` naming the valid range).
    """
    if start_line > max(len(lines), 1):
        valid = f"has lines 1-{len(lines)}" if lines else "is empty"
        raise ToolError(
            message=f"start_line {start_line} is past the end; this {noun} {valid}.",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    start_index = start_line - 1
    window = lines[start_index : start_index + max_lines] if max_lines else lines[start_index:]
    width = len(str(len(lines)))
    page_lines: list[str] = []
    used_chars = 0
    for index, line in enumerate(window):
        next_size = used_chars + len(_numbered(start_line + index, line, width)) + bool(page_lines)
        if next_size > READ_PAGE_CHARS:
            break
        page_lines.append(line)
        used_chars = next_size
    return LinePage(start_line=start_line, lines=page_lines, total_lines=len(lines))


def render_line_page(header: list[str], page: LinePage) -> str:
    """Render ``header``, the continuation and range lines, and the page's numbered lines."""
    width = len(str(page.total_lines))
    next_line = f"**Next:** start_line={page.next_start_line}" if page.next_start_line is not None else None
    rendered = list(header)
    if next_line is not None:
        rendered.append(next_line)
    if page.total_lines:
        rendered.append(f"**Lines:** {page.start_line}-{page.end_line} of {page.total_lines}")
    else:
        rendered.append("**Lines:** none (empty)")
    rendered.extend(
        [
            "",
            "**Content:**",
            "\n".join(_numbered(page.start_line + index, line, width) for index, line in enumerate(page.lines)),
        ]
    )
    if next_line is not None:
        rendered.extend(["", next_line])
    return "\n".join(rendered)


__all__ = [
    "MAX_PAGE_LINES",
    "MAX_PAGE_LINE_CHARS",
    "START_LINE_MAX",
    "LINE_PAGE_CONTRACT",
    "LinePage",
    "MaxLines",
    "StartLine",
    "render_line_page",
    "select_line_page",
    "split_page_lines",
]
