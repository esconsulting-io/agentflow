"""
Lightweight prompt builder.

"""

from __future__ import annotations


class Prompt:
    """
    Builder for assembling prompt text.

    - `add(...)` appends raw text sections
    - `add_block(...)` wraps content in `<block_id>...</block_id>` unless already wrapped
    """

    def __init__(self, *, sep: str = "\n\n"):
        self._parts: list[str] = []
        self._sep = sep

    def add(self, text: str | None) -> Prompt:
        if text is None:
            return self
        s = str(text).strip()
        if not s:
            return self
        self._parts.append(s)
        return self

    def add_block(self, block_id: str, content: str | None) -> Prompt:
        if content is None:
            return self
        s = str(content).strip()
        if not s:
            return self
        self._parts.append(self._wrap_block(block_id, s))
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


__all__ = ["Prompt"]
