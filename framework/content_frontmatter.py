"""
Shared YAML-frontmatter parser used by prompt and skill filesystem discovery.

PROMPT.md and SKILL.md both use the ``---\\nYAML\\n---\\nbody`` convention. One
parser prevents the two discovery paths from drifting (they did before this
was extracted — skills trimmed the body with ``.strip()``; prompts used
``.lstrip("\\n").rstrip()``; neither was wrong, but inconsistency is a smell).

Caller picks body trimming. Returns the raw body text so each kind of file
can apply its own whitespace policy (skills preserve nothing; prompts
preserve indentation that matters in markdown code blocks).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    """Return ``(metadata, raw_body)`` from a YAML-frontmatter markdown file.

    Raises ``ValueError`` (wrapping ``yaml.YAMLError`` where applicable) if:
    - The file does not start with ``---``
    - The frontmatter is not closed by a second ``---``
    - The YAML is invalid
    - The YAML decodes to anything other than a mapping
    """
    content = path.read_text(encoding="utf-8").lstrip("\ufeff")
    if not content.startswith("---"):
        raise ValueError(f"{path.name} must start with YAML frontmatter (---)")
    parts = content.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"{path.name} frontmatter not closed with ---")
    try:
        metadata = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {path.name} frontmatter: {e}") from e
    if not isinstance(metadata, dict):
        raise ValueError(f"{path.name} frontmatter must be a YAML mapping")
    return metadata, parts[2]


__all__ = ["parse_frontmatter"]
