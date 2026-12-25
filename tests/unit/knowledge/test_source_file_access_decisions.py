"""Invalid exclusion sets cannot become permissive file-list reads."""

from uuid import uuid4

import pytest

from agentflow_core.knowledge import source_files


@pytest.mark.parametrize("field", ["denied_document_ids", "denied_file_names"])
@pytest.mark.parametrize("value", [None, False])
async def test_invalid_file_access_decisions_fail_before_database_read(monkeypatch, field, value):
    def forbidden_read(_session=None):
        pytest.fail("Invalid access decisions reached the database")

    monkeypatch.setattr(source_files, "tenant_session_scope", forbidden_read)
    with pytest.raises(ValueError):
        await source_files.read_source_file_page(kb_id=uuid4(), **{field: (value,)})
