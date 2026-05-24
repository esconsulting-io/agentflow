"""
Data Loading Tool

Loads uploaded files into DuckDB tables for analysis.
Integrates with the existing file attachment system.
"""

import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import os
from pathlib import Path
import re
import threading
from typing import Any

import duckdb
import pandas as pd

from framework.attachments.ingestion import get_attachment_content
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()

_DUCKDB_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def require_duckdb_identifier(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if value != value.strip():
        raise ValueError(f"{field_name} must be a canonical, unpadded DuckDB identifier")
    if not _DUCKDB_IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a bare DuckDB identifier")
    return value


def _validate_table_prefix(table_prefix: str) -> str:
    try:
        table_prefix = require_duckdb_identifier(table_prefix, field_name="table_prefix")
    except ValueError as exc:
        raise ValueError("table_prefix must match [A-Za-z_][A-Za-z0-9_]{0,62}") from exc
    if len(table_prefix) > 63:
        raise ValueError("table_prefix must match [A-Za-z_][A-Za-z0-9_]{0,62}")
    return table_prefix


def _scope_label_fragment(value: str) -> str:
    label = re.sub(r"[^A-Za-z0-9_]", "_", value).strip("_").lower()
    return label[:32] or "tenant"


def quote_duckdb_identifier(name: str) -> str:
    """Quote a DuckDB identifier without changing the displayed table name."""
    require_duckdb_identifier(name, field_name="identifier")
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _replace_table_from_dataframe(conn, table_name: str, df) -> None:
    """Persist a pandas dataframe into a scoped DuckDB table."""
    temp_view = f"__load_data_{table_name}"
    conn.register(temp_view, df)
    try:
        conn.execute(
            f"CREATE OR REPLACE TABLE {quote_duckdb_identifier(table_name)} AS "
            f"SELECT * FROM {quote_duckdb_identifier(temp_view)}"
        )
    finally:
        unregister = getattr(conn, "unregister", None)
        if callable(unregister):
            unregister(temp_view)


# DuckDB connections are scoped to the active tenant/user context and resolved
# DB path so loaded analysis tables cannot bleed across principals or test/env
# path overrides.
_duckdb_connections: OrderedDict[tuple[str, str], Any] = OrderedDict()
_connection_lock = threading.Lock()


def _configured_connection_limit() -> int:
    raw_limit = os.getenv("MAX_DUCKDB_CONNECTIONS", "64")
    try:
        limit = int(raw_limit)
    except ValueError as e:
        raise ValueError("MAX_DUCKDB_CONNECTIONS must be a positive integer") from e
    if limit <= 0:
        raise ValueError("MAX_DUCKDB_CONNECTIONS must be a positive integer")
    return limit


MAX_DUCKDB_CONNECTIONS = _configured_connection_limit()


def _current_analysis_scope_key() -> str:
    tenant_id = get_tenant_id()
    user_id = get_user_id()
    if not tenant_id or not user_id:
        raise RuntimeError("DuckDB analysis requires tenant and user context")
    raw_scope = f"{tenant_id}:{user_id}"
    digest = hashlib.sha256(raw_scope.encode("utf-8")).hexdigest()[:16]
    tenant_label = _scope_label_fragment(tenant_id)
    return f"{tenant_label}_{digest}"


def _duckdb_path_for_scope(scope_key: str) -> Path:
    configured_path = os.getenv("DUCKDB_PATH")
    if configured_path:
        base_path = Path(configured_path)
        if base_path.suffix:
            return base_path.with_name(f"{base_path.stem}_{scope_key}{base_path.suffix}")
        return base_path / f"{scope_key}.duckdb"
    return Path("uploads", ".cache", "duckdb", scope_key, "agent_analysis.duckdb")


def _close_duckdb_connection(connection: Any) -> None:
    close = getattr(connection, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def close_duckdb_connections() -> None:
    """Close all cached DuckDB analysis connections."""
    with _connection_lock:
        while _duckdb_connections:
            _close_duckdb_connection(_duckdb_connections.popitem(last=False)[1])


def get_duckdb_connection():
    """Get or create the current tenant/user-scoped DuckDB connection.

    Use a file-backed database so multiple sandboxes/process contexts can share
    state for the same principal. ``DUCKDB_PATH`` may point to either a base
    directory or a file name; the active scope is always appended.
    """
    scope_key = _current_analysis_scope_key()
    db_path = _duckdb_path_for_scope(scope_key).resolve(strict=False)
    cache_key = (scope_key, str(db_path))
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with _connection_lock:
        connection = _duckdb_connections.get(cache_key)
        if connection is not None:
            _duckdb_connections.move_to_end(cache_key)
            return connection

        while len(_duckdb_connections) >= MAX_DUCKDB_CONNECTIONS:
            _close_duckdb_connection(_duckdb_connections.popitem(last=False)[1])

        connection = duckdb.connect(str(db_path))
        _duckdb_connections[cache_key] = connection
        logger.info(f"Created new DuckDB connection for analysis scope at {db_path}")
        return connection


# @tool(
#     agent=MAIN_AGENT_NAME,
#     name="load_data",
#     label="Load Data",
#     description="Load uploaded files into DuckDB tables for SQL analysis. Supports CSV, JSON, XLSX files.",
#     tags=["data", "duckdb", "loading"],
#     group="data_analysis",
#     icon="duckdb",
# )
async def load_data(file_ids: list[str], table_prefix: str = "data") -> dict[str, Any]:
    """
    Load uploaded files into DuckDB tables.

    Args:
        file_ids: List of file IDs from uploaded attachments
        table_prefix: Prefix for table names (default: 'data')

    Returns:
        Dictionary with table information and loading status

    Examples:
        >>> load_data(file_ids=["file-123"], table_prefix="sales")
        {
            "loaded_tables": ["sales_1"],
            "total_rows": 1000,
            "table_info": {...}
        }
    """
    try:
        if not isinstance(file_ids, list) or not file_ids:
            raise ValueError("file_ids must be a non-empty list")

        validated_file_ids: list[str] = []
        for raw_file_id in file_ids:
            if not isinstance(raw_file_id, str):
                raise ValueError("file_ids entries must be strings")
            if not raw_file_id:
                raise ValueError("file_ids cannot contain empty values")
            if raw_file_id != raw_file_id.strip():
                raise ValueError("file_ids entries must be canonical, unpadded strings")
            validated_file_ids.append(raw_file_id)

        validated_prefix = _validate_table_prefix(table_prefix)
        conn = get_duckdb_connection()
        loaded_tables = []
        total_rows = 0
        table_info = {}

        # Fetch all attachments concurrently
        attachment_results = await asyncio.gather(
            *(get_attachment_content(fid) for fid in validated_file_ids),
            return_exceptions=True,
        )
        attachments: list[dict[str, Any]] = []
        for file_id, result in zip(validated_file_ids, attachment_results, strict=True):
            if isinstance(result, Exception):
                raise result
            if not result:
                raise ValueError(f"Attachment not found: {file_id}")
            if not isinstance(result, dict):
                raise ValueError(f"Attachment payload must be a dictionary: {file_id}")
            attachments.append(result)

        # Load into DuckDB sequentially (single-connection DB)
        for i, (file_id, attachment) in enumerate(zip(validated_file_ids, attachments, strict=True)):
            metadata = attachment.get("metadata")
            if not isinstance(metadata, dict):
                raise ValueError(f"Attachment metadata must be a dictionary: {file_id}")
            file_name = metadata.get("original_name")
            file_type = metadata.get("file_type")
            file_path = metadata.get("file_path")
            if not isinstance(file_name, str) or not file_name:
                raise ValueError(f"Attachment metadata missing original_name: {file_id}")
            if not isinstance(file_type, str) or not file_type:
                raise ValueError(f"Attachment metadata missing file_type: {file_id}")
            if not isinstance(file_path, str) or not file_path:
                raise ValueError(f"Attachment metadata missing file_path: {file_id}")
            if file_type not in {".csv", ".json", ".xlsx", ".xls"}:
                raise ValueError(f"Unsupported file type for data loading: {file_type}")

            table_name = f"{validated_prefix}_{i + 1}"
            table_identifier = quote_duckdb_identifier(table_name)

            logger.info(f"Loading {file_name} ({file_type}) into table '{table_name}'")

            try:
                # Load based on file type
                if file_type == ".csv":
                    # Use DuckDB's native CSV reader for better performance
                    conn.execute(
                        f"""
                        CREATE OR REPLACE TABLE {table_identifier} AS
                        SELECT * FROM read_csv_auto(?)
                    """,
                        [file_path],
                    )

                elif file_type == ".json":
                    # Load JSON through pandas
                    df = pd.read_json(file_path)
                    _replace_table_from_dataframe(conn, table_name, df)

                elif file_type in [".xlsx", ".xls"]:
                    # Load Excel through pandas
                    df = pd.read_excel(file_path)
                    _replace_table_from_dataframe(conn, table_name, df)

                # Get table information
                row_count = conn.execute(f"SELECT COUNT(*) FROM {table_identifier}").fetchone()[0]
                columns = [col[0] for col in conn.execute(f"DESCRIBE {table_identifier}").fetchall()]

                loaded_tables.append(table_name)
                total_rows += row_count

                table_info[table_name] = {
                    "source_file": file_name,
                    "file_type": file_type,
                    "row_count": row_count,
                    "column_count": len(columns),
                    "columns": columns,
                }

                logger.info(f"Successfully loaded '{table_name}': {row_count:,} rows, {len(columns)} columns")

            except (duckdb.Error, KeyError, OSError, RuntimeError, TypeError, ValueError) as e:
                raise RuntimeError(f"Failed to load {file_name}: {e}") from e

        result = {
            "status": "success",
            "loaded_tables": loaded_tables,
            "total_tables": len(loaded_tables),
            "total_rows": total_rows,
            "table_info": table_info,
            "message": f"Successfully loaded {len(loaded_tables)} table(s) with {total_rows:,} total rows",
        }

        return result

    except (duckdb.Error, KeyError, OSError, RuntimeError, TypeError, ValueError) as e:
        safe_error = redact_text(str(e), max_chars=1000)
        logger.error(f"Error in load_data: {safe_error}")
        return {
            "status": "error",
            "message": f"Failed to load data: {safe_error}",
            "loaded_tables": [],
            "total_tables": 0,
            "total_rows": 0,
            "table_info": {},
        }


# @tool(
#     agent=MAIN_AGENT_NAME,
#     name="list_tables",
#     label="List Tables",
#     description="List all available tables in the DuckDB database with their schema information.",
#     tags=["data", "duckdb", "schema"],
#     group="data_analysis",
#     icon="duckdb",
# )
def list_tables() -> dict[str, Any]:
    """
    List all tables in the current DuckDB database.

    Returns:
        Dictionary with table names and their schema information

    Examples:
        >>> list_tables()
        {
            "tables": ["data_1", "data_2"],
            "schemas": {...}
        }
    """
    try:
        conn = get_duckdb_connection()

        # Get all table names
        tables = conn.execute("SHOW TABLES").fetchall()
        table_names = [table[0] for table in tables]

        schemas = {}
        total_rows = 0

        for table_name in table_names:
            table_identifier = quote_duckdb_identifier(str(table_name))
            # Get schema information
            columns_info = conn.execute(f"DESCRIBE {table_identifier}").fetchall()
            row_count = conn.execute(f"SELECT COUNT(*) FROM {table_identifier}").fetchone()[0]

            schemas[table_name] = {
                "columns": [{"name": col[0], "type": col[1], "nullable": col[2] == "YES"} for col in columns_info],
                "row_count": row_count,
                "column_count": len(columns_info),
            }
            total_rows += row_count

        return {
            "status": "success",
            "tables": table_names,
            "total_tables": len(table_names),
            "total_rows": total_rows,
            "schemas": schemas,
            "message": f"Found {len(table_names)} table(s) with {total_rows:,} total rows",
        }

    except (duckdb.Error, OSError, RuntimeError, ValueError) as e:
        safe_error = redact_text(str(e), max_chars=1000)
        logger.error(f"Error in list_tables: {safe_error}")
        return {
            "status": "error",
            "message": f"Failed to list tables: {safe_error}",
            "tables": [],
            "schemas": {},
        }
