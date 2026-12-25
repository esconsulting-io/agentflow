"""A malformed upload is the client's fault (400); a server bug while parsing is not (rulebook ERR-5)."""

import io
from typing import Any

from fastapi import HTTPException, UploadFile
import pytest

from agentflow_core.app.endpoints import files


async def _submit(content: bytes, filename: str = "items.jsonl") -> Any:
    upload = UploadFile(file=io.BytesIO(content), filename=filename)
    arguments = dict.fromkeys(
        [
            "operation",
            "categories",
            "summary_instructions",
            "extraction_instructions",
            "fields",
            "runtime_categories",
            "include_context",
            "system_prompt",
            "user_prompt_template",
            "template",
            "response_format",
            "model",
            "temperature",
            "max_tokens",
            "max_concurrent",
            "webhook_url",
            "webhook_secret",
            "current_user",
        ]
    )
    return await files.submit_uploaded_batch_file(file=upload, multi_label=False, **arguments)


@pytest.mark.parametrize(
    "content,detail_start",
    [
        (b'{"content": "ok"}\nnot json\n', "JSONL line 2 is not valid JSON"),
        (b"\xff\xfe\x00broken", "'utf-8' codec can't decode"),
        (b'{"content": ' * 100_000 + b"1", "Failed to parse file: maximum recursion depth exceeded"),
    ],
    ids=["malformed-jsonl", "not-utf8", "nested-too-deep"],
)
async def test_a_malformed_upload_is_a_400_with_the_parse_error(content, detail_start):
    with pytest.raises(HTTPException) as error:
        await _submit(content)
    assert error.value.status_code == 400
    assert error.value.detail.startswith(detail_start), error.value.detail


async def test_a_bug_while_parsing_propagates_instead_of_blaming_the_upload(monkeypatch):
    def broken_parser(content: str, *, file_format: str) -> list[dict[str, Any]]:
        raise KeyError("parser bug")

    monkeypatch.setattr(files, "parse_upload_file", broken_parser)
    with pytest.raises(KeyError, match="parser bug"):
        await _submit(b'{"content": "ok"}\n')
