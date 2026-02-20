"""Unit tests for strict load_data contract behavior."""

import pytest

from tools.data import load_data as load_data_module


pytestmark = [pytest.mark.unit, pytest.mark.smoke]


class _FakeResult:
    def __init__(self, query: str):
        self.query = query

    def fetchone(self):
        return (10,)

    def fetchall(self):
        if self.query.strip().upper().startswith("DESCRIBE"):
            return [("col_a", "VARCHAR"), ("col_b", "INTEGER")]
        return []


class _FakeConn:
    def __init__(self):
        self.queries: list[str] = []

    def execute(self, query: str):
        self.queries.append(query)
        return _FakeResult(query)

    def register(self, _table_name: str, _df):
        return None


@pytest.mark.asyncio
async def test_load_data_requires_non_empty_file_ids():
    result = await load_data_module.load_data([])
    assert result["status"] == "error"
    assert "non-empty list" in result["message"]


@pytest.mark.asyncio
async def test_load_data_fails_on_missing_attachment(monkeypatch):
    async def _fake_get_attachment_content(_file_id: str):
        return None

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: _FakeConn())

    result = await load_data_module.load_data(["file-1"])
    assert result["status"] == "error"
    assert "Attachment not found: file-1" in result["message"]


@pytest.mark.asyncio
async def test_load_data_fails_on_unsupported_file_type(monkeypatch):
    async def _fake_get_attachment_content(_file_id: str):
        return {
            "metadata": {
                "original_name": "doc.txt",
                "file_type": ".txt",
                "file_path": "/tmp/doc.txt",
            }
        }

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: _FakeConn())

    result = await load_data_module.load_data(["file-1"])
    assert result["status"] == "error"
    assert "Unsupported file type for data loading: .txt" in result["message"]


@pytest.mark.asyncio
async def test_load_data_succeeds_for_csv(monkeypatch):
    async def _fake_get_attachment_content(_file_id: str):
        return {
            "metadata": {
                "original_name": "sales.csv",
                "file_type": ".csv",
                "file_path": "/tmp/sales.csv",
            }
        }

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: _FakeConn())

    result = await load_data_module.load_data([" file-1 "], table_prefix="sales")
    assert result["status"] == "success"
    assert result["total_tables"] == 1
    assert result["loaded_tables"] == ["sales_1"]
    assert result["total_rows"] == 10
