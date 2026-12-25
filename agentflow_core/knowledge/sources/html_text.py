"""Shared HTML extraction for web pages and uploaded documents."""

from __future__ import annotations

from agentflow_core.document_parsing.native_parser import read_native_document


async def read_html(file_path: str) -> tuple[str, dict]:
    """Read every document section while excluding executable and navigation markup."""

    return await read_native_document("knowledge_html", file_path)
