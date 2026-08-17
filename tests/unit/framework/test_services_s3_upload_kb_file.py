"""``upload_kb_file`` returns the bare s3_key and performs no post-upload metadata HEAD."""

from unittest.mock import AsyncMock

import pytest

from framework.services import s3_service as module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def test_upload_kb_file_returns_bare_key_without_metadata_head() -> None:
    service = module.S3Service("acme")
    service.upload_file = AsyncMock(return_value="knowledge_bases/kb-1/source.txt")
    service.get_file_metadata = AsyncMock()

    result = await service.upload_kb_file("kb-1", "/tmp/source.txt")

    assert result == "knowledge_bases/kb-1/source.txt"
    service.upload_file.assert_awaited_once_with(
        "/tmp/source.txt",
        "knowledge_bases",
        "kb-1",
        "source.txt",
        metadata={"kb_id": "kb-1", "original_filename": "source.txt"},
    )
    service.get_file_metadata.assert_not_called()
