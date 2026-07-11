"""Unit tests for strict load_data contract behavior."""

import pytest

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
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
        self.queries: list[tuple[str, object | None]] = []
        self.registered: list[str] = []
        self.unregistered: list[str] = []

    def execute(self, query: str, params=None):
        self.queries.append((query, params))
        return _FakeResult(query)

    def register(self, table_name: str, _df):
        self.registered.append(table_name)
        return None

    def unregister(self, table_name: str):
        self.unregistered.append(table_name)
        return None


def test_duckdb_connection_is_scoped_by_tenant_and_user(monkeypatch, tmp_path):
    created_paths: list[str] = []

    def _fake_connect(path: str):
        created_paths.append(path)
        return object()

    monkeypatch.setenv("DUCKDB_PATH", str(tmp_path / "agent_analysis.duckdb"))
    monkeypatch.setattr(load_data_module.duckdb, "connect", _fake_connect)
    load_data_module._duckdb_connections.clear()
    clear_context()

    try:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id="Tenant-A",
            user_id=canonical_test_user_id("auth0|user-one"),
        )
        first = load_data_module.get_duckdb_connection()
        again = load_data_module.get_duckdb_connection()

        set_full_context_fixture(
            bearer_token=None,
            tenant_id="Tenant-A",
            user_id=canonical_test_user_id("auth0|user-two"),
        )
        second_user = load_data_module.get_duckdb_connection()
    finally:
        clear_context()
        load_data_module._duckdb_connections.clear()

    assert first is again
    assert first is not second_user
    assert len(created_paths) == 2
    assert created_paths[0] != created_paths[1]
    assert all(path.startswith(str(tmp_path)) for path in created_paths)
    assert all("user-one" not in path and "user-two" not in path for path in created_paths)


def test_duckdb_connection_cache_includes_configured_path(monkeypatch, tmp_path):
    created_paths: list[str] = []

    def _fake_connect(path: str):
        created_paths.append(path)
        return object()

    monkeypatch.setattr(load_data_module.duckdb, "connect", _fake_connect)
    load_data_module._duckdb_connections.clear()
    clear_context()

    try:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id="Tenant-A",
            user_id=canonical_test_user_id("auth0|user-one"),
        )
        monkeypatch.setenv("DUCKDB_PATH", str(tmp_path / "one.duckdb"))
        first = load_data_module.get_duckdb_connection()

        monkeypatch.setenv("DUCKDB_PATH", str(tmp_path / "two.duckdb"))
        second = load_data_module.get_duckdb_connection()
    finally:
        clear_context()
        load_data_module._duckdb_connections.clear()

    assert first is not second
    assert len(created_paths) == 2
    assert created_paths[0].endswith(".duckdb")
    assert created_paths[1].endswith(".duckdb")
    assert created_paths[0] != created_paths[1]


def test_duckdb_connection_cache_key_uses_resolved_path(monkeypatch, tmp_path):
    created_paths: list[str] = []

    def _fake_connect(path: str):
        created_paths.append(path)
        return object()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DUCKDB_PATH", "analysis.duckdb")
    monkeypatch.setattr(load_data_module.duckdb, "connect", _fake_connect)
    load_data_module._duckdb_connections.clear()
    clear_context()

    try:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id="Tenant-A",
            user_id=canonical_test_user_id("auth0|user-one"),
        )
        load_data_module.get_duckdb_connection()
    finally:
        clear_context()
        load_data_module._duckdb_connections.clear()

    assert len(created_paths) == 1
    assert created_paths[0].startswith(str(tmp_path))


def test_duckdb_connection_requires_tenant_and_user_context():
    clear_context()
    load_data_module._duckdb_connections.clear()

    with pytest.raises(RuntimeError, match="requires tenant and user context"):
        load_data_module.get_duckdb_connection()


def test_configured_connection_limit_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv("MAX_DUCKDB_CONNECTIONS", "0")
    with pytest.raises(ValueError, match="positive integer"):
        load_data_module._configured_connection_limit()


def test_duckdb_connection_cache_evicts_and_closes_oldest(monkeypatch, tmp_path):
    class FakeConnection:
        def __init__(self, path: str):
            self.path = path
            self.closed = False

        def close(self):
            self.closed = True

    created_connections: list[FakeConnection] = []

    def _fake_connect(path: str):
        connection = FakeConnection(path)
        created_connections.append(connection)
        return connection

    monkeypatch.setenv("DUCKDB_PATH", str(tmp_path / "agent_analysis.duckdb"))
    monkeypatch.setattr(load_data_module.duckdb, "connect", _fake_connect)
    monkeypatch.setattr(load_data_module, "MAX_DUCKDB_CONNECTIONS", 2)
    load_data_module._duckdb_connections.clear()
    clear_context()
    first_evicted = False
    cache_size_after_eviction = 0

    try:
        for user_id in (
            canonical_test_user_id("auth0|user-one"),
            canonical_test_user_id("auth0|user-two"),
            canonical_test_user_id("auth0|user-three"),
        ):
            set_full_context_fixture(
                bearer_token=None,
                tenant_id="Tenant-A",
                user_id=user_id,
            )
            load_data_module.get_duckdb_connection()
        first_evicted = created_connections[0].closed
        cache_size_after_eviction = len(load_data_module._duckdb_connections)
    finally:
        clear_context()
        load_data_module.close_duckdb_connections()

    assert len(created_connections) == 3
    assert first_evicted is True
    assert cache_size_after_eviction == 2
    assert created_connections[0].closed is True
    assert created_connections[1].closed is True
    assert created_connections[2].closed is True


@pytest.mark.asyncio
async def test_load_data_requires_non_empty_file_ids():
    with pytest.raises(ToolError, match="non-empty list"):
        await load_data_module.load_data([])


@pytest.mark.asyncio
async def test_load_data_rejects_padded_file_ids():
    with pytest.raises(ToolError, match="canonical, unpadded strings"):
        await load_data_module.load_data([" file-1 "])


@pytest.mark.asyncio
async def test_load_data_rejects_non_canonical_table_prefix():
    with pytest.raises(ToolError, match="table_prefix must match"):
        await load_data_module.load_data(["file-1"], table_prefix='sales"drop')


@pytest.mark.asyncio
async def test_load_data_fails_on_missing_attachment(monkeypatch):
    async def _fake_get_attachment_content(_file_id: str):
        return None

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: _FakeConn())

    with pytest.raises(ToolError, match="Attachment not found: file-1"):
        await load_data_module.load_data(["file-1"])


@pytest.mark.asyncio
async def test_load_data_rejects_malformed_attachment_metadata(monkeypatch):
    async def _fake_get_attachment_content(_file_id: str):
        return {"metadata": None}

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: _FakeConn())

    with pytest.raises(ToolError, match="Attachment metadata must be a dictionary: file-1"):
        await load_data_module.load_data(["file-1"])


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

    with pytest.raises(ToolError, match=r"Unsupported file type for data loading: \.txt"):
        await load_data_module.load_data(["file-1"])


@pytest.mark.asyncio
async def test_load_data_succeeds_for_csv(monkeypatch):
    fake_conn = _FakeConn()

    async def _fake_get_attachment_content(_file_id: str):
        return {
            "metadata": {
                "original_name": "sales.csv",
                "file_type": ".csv",
                "file_path": "/tmp/sales'2026.csv",
            }
        }

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: fake_conn)

    result = await load_data_module.load_data(["file-1"], table_prefix="sales")
    assert result["status"] == "success"
    assert result["total_tables"] == 1
    assert result["loaded_tables"] == ["sales_1"]
    assert result["total_rows"] == 10
    assert fake_conn.queries[0][0].count("?") == 1
    assert fake_conn.queries[0][1] == ["/tmp/sales'2026.csv"]


def test_list_tables_raises_tool_error_for_duckdb_failure(monkeypatch):
    class BrokenConn:
        def execute(self, _query: str):
            raise load_data_module.duckdb.Error("duckdb failed")

    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: BrokenConn())

    with pytest.raises(ToolError, match="Failed to list tables: duckdb failed"):
        load_data_module.list_tables()


@pytest.mark.asyncio
async def test_load_data_persists_dataframe_formats_as_real_tables(monkeypatch):
    fake_conn = _FakeConn()

    async def _fake_get_attachment_content(_file_id: str):
        return {
            "metadata": {
                "original_name": "records.json",
                "file_type": ".json",
                "file_path": "/tmp/records.json",
            }
        }

    monkeypatch.setattr(load_data_module, "get_attachment_content", _fake_get_attachment_content)
    monkeypatch.setattr(load_data_module, "get_duckdb_connection", lambda: fake_conn)
    monkeypatch.setattr(load_data_module.pd, "read_json", lambda _path: object())

    result = await load_data_module.load_data(["file-1"], table_prefix="sales_drop")

    assert result["status"] == "success"
    assert result["loaded_tables"] == ["sales_drop_1"]
    assert fake_conn.registered == ["__load_data_sales_drop_1"]
    assert fake_conn.unregistered == ["__load_data_sales_drop_1"]
    create_queries = [query for query, _params in fake_conn.queries if "CREATE OR REPLACE TABLE" in query]
    assert create_queries
    assert '"sales_drop_1"' in create_queries[0]
