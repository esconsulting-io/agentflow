"""
Shared YAML-frontmatter parser used by prompt and skill filesystem discovery.

PROMPT.md and SKILL.md both use the ``---\\nYAML\\n---\\nbody`` convention. One
parser keeps the two discovery paths consistent in how they parse and trim.

Caller picks body trimming. Returns the raw body text so each kind of file
can apply its own whitespace policy (skills preserve nothing; prompts
preserve indentation that matters in markdown code blocks).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def parse_frontmatter_text(content: str, *, source_name: str, required: bool = True) -> tuple[dict[str, Any], str]:
    """Return metadata and body; optional frontmatter also accepts plain Markdown."""
    content = content.removeprefix("\ufeff")
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        if not required:
            return {}, content
        raise ValueError(f"{source_name} must start with YAML frontmatter (---)")
    closing_index = next(
        (index for index, line in enumerate(lines[1:], start=1) if line.rstrip("\r\n") == "---"),
        None,
    )
    if closing_index is None:
        if not required:
            return {}, content
        raise ValueError(f"{source_name} frontmatter not closed with ---")
    header = "".join(lines[1:closing_index])
    # Two Markdown rules may surround a heading or prose, with no YAML fields.
    if not required and header.strip() and ":" not in header and not header.lstrip().startswith(("{", "[")):
        return {}, content
    try:
        metadata = yaml.safe_load(header)
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {source_name} frontmatter: {e}") from e
    if not required and not header.strip():
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError(f"{source_name} frontmatter must be a YAML mapping")
    return metadata, "".join(lines[closing_index + 1 :])


def parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    """Return ``(metadata, raw_body)`` from a YAML-frontmatter markdown file.

    Raises ``ValueError`` (wrapping ``yaml.YAMLError`` where applicable) if:
    - The file does not start with ``---``
    - The frontmatter is not closed by a second ``---``
    - The YAML is invalid
    - The YAML decodes to anything other than a mapping
    """
    return parse_frontmatter_text(path.read_text(encoding="utf-8"), source_name=path.name)


__all__ = ["parse_frontmatter", "parse_frontmatter_text"]
