import os
import json
import pandas as pd

from tools.data.load_data import load_data, get_duckdb_connection
from tools.data.python_analysis import python_analysis
from tools.data.sql_query import sql_query


def _create_temp_csv(tmp_path, rows=5):
    df = pd.DataFrame({
        "id": list(range(1, rows + 1)),
        "name": [f"item_{i}" for i in range(1, rows + 1)],
        "price": [i * 10 for i in range(1, rows + 1)],
    })
    file_path = tmp_path / "sample.csv"
    df.to_csv(file_path, index=False)
    return df, str(file_path)


def test_load_data_and_list_tables(tmp_path, monkeypatch):
    # Fake attachment system: patch get_attachment_content to return our local file path
    from tools.data import load_data as ld

    df, file_path = _create_temp_csv(tmp_path, rows=7)

    def fake_get_attachment_content(file_id):
        return {
            "metadata": {
                "original_name": "sample.csv",
                "file_type": ".csv",
                "file_path": file_path,
            }
        }

    monkeypatch.setattr(ld, "get_attachment_content", lambda fid: fake_get_attachment_content(fid))

    # Load data into DuckDB
    resp = load_data(file_ids=["file-1"], table_prefix="testtbl")
    assert resp["status"] in ("success", "warning")
    assert "loaded_tables" in resp
    assert len(resp["loaded_tables"]) == 1

    table_name = resp["loaded_tables"][0]
    assert table_name.startswith("testtbl_")

    # Verify rows via DuckDB directly
    conn = get_duckdb_connection()
    count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    assert count == 7

    # List tables API
    from tools.data.load_data import list_tables
    lt = list_tables()
    assert lt["status"] == "success"
    assert table_name in lt["tables"]
    assert lt["schemas"][table_name]["row_count"] == 7


def test_sql_query(tmp_path, monkeypatch):
    # Prepare table
    from tools.data import load_data as ld
    df, file_path = _create_temp_csv(tmp_path, rows=4)

    def fake_get_attachment_content(file_id):
        return {
            "metadata": {
                "original_name": "sample.csv",
                "file_type": ".csv",
                "file_path": file_path,
            }
        }

    monkeypatch.setattr(ld, "get_attachment_content", lambda fid: fake_get_attachment_content(fid))
    resp = load_data(file_ids=["file-1"], table_prefix="qtbl")
    assert resp["status"] in ("success", "warning")
    table_name = resp["loaded_tables"][0]

    # Run SQL query
    import asyncio

    async def run():
        return await sql_query(f"SELECT * FROM {table_name} ORDER BY id")

    qresp = asyncio.get_event_loop().run_until_complete(run())
    assert qresp["status"] == "success"
    assert qresp["summary"]["row_count"] == 4
    assert set(qresp["summary"]["columns"]) >= {"id", "name", "price"}


def test_python_analysis_with_table(tmp_path, monkeypatch):
    # Prepare table
    from tools.data import load_data as ld
    df, file_path = _create_temp_csv(tmp_path, rows=3)

    def fake_get_attachment_content(file_id):
        return {
            "metadata": {
                "original_name": "sample.csv",
                "file_type": ".csv",
                "file_path": file_path,
            }
        }

    monkeypatch.setattr(ld, "get_attachment_content", lambda fid: fake_get_attachment_content(fid))
    resp = load_data(file_ids=["file-1"], table_prefix="atbl")
    assert resp["status"] in ("success", "warning")
    table_name = resp["loaded_tables"][0]

    # Run analysis code
    code = """
result = {
  "row_count": int(df.shape[0]),
  "column_count": int(df.shape[1]),
  "columns": list(df.columns)
}
"""
    aresp = python_analysis(code=code, table_name=table_name)
    assert aresp["status"] == "success"
    assert aresp["result"]["result"] == {
        "row_count": 3,
        "column_count": 3,
        "columns": ["id", "name", "price"],
    }

