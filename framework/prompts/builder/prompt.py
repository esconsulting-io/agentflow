"""
Lightweight prompt builder.

"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeAlias


BlockInput: TypeAlias = str | tuple[str, str | None]


class Prompt:
    """
    Builder for assembling prompt text.

    - `add(...)` appends raw text sections
    - `add_block(...)` wraps content in `<block_id>...</block_id>` unless already wrapped
    - `add_blocks(...)` supports either:
        - iterable of block ids (strings) + a `render(block_id) -> content` function
        - iterable of (block_id, content) tuples
        - iterable of raw strings (no render) which are treated as raw text
    """

    def __init__(self, *, sep: str = "\n\n"):
        self._parts: list[str] = []
        self._sep = sep

    def add(self, text: str | None) -> "Prompt":
        if text is None:
            return self
        s = str(text).strip()
        if not s:
            return self
        self._parts.append(s)
        return self

    def add_block(self, block_id: str, content: str | None) -> "Prompt":
        if content is None:
            return self
        s = str(content).strip()
        if not s:
            return self
        self._parts.append(self._wrap_block(block_id, s))
        return self

    def add_blocks(
        self,
        blocks: Iterable[BlockInput],
        *,
        render: Callable[[str], str | None] | None = None,
    ) -> "Prompt":
        for item in blocks:
            if isinstance(item, tuple) and len(item) == 2:
                block_id, content = item
                self.add_block(block_id, content)
                continue

            if isinstance(item, str):
                if render is not None:
                    self.add_block(item, render(item))
                else:
                    # Treat as raw text when no renderer is provided.
                    self.add(item)
                continue

            # Unknown type; ignore silently to keep builder forgiving.
        return self

    def render(self) -> str:
        return self._sep.join([p for p in self._parts if p and p.strip()]).strip()

    @staticmethod
    def _wrap_block(block_id: str, content: str) -> str:
        c = content.strip()
        open_tag = f"<{block_id}>"
        close_tag = f"</{block_id}>"
        if c.startswith(open_tag) and c.endswith(close_tag):
            return content
        return f"{open_tag}\n{content}\n{close_tag}"


__all__ = ["Prompt", "BlockInput"]


