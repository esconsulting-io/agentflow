"""
Data Loading Tool

Loads uploaded files into DuckDB tables for analysis.
Integrates with the existing file attachment system.
"""

import asyncio
import os
from pathlib import Path
import re
import threading
from typing import Any

import duckdb
import pandas as pd

from framework.attachments.ingestion import get_attachment_content
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _sanitize_identifier(name: str) -> str:
    """Sanitize SQL identifier to alphanumeric and underscore only.

    Prevents SQL injection via table/column names.
    """
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "", name)
    # Ensure it doesn't start with a number
    if sanitized and sanitized[0].isdigit():
        sanitized = "_" + sanitized
    return sanitized or "table"


# Global DuckDB connection (in-memory) with thread safety
_duckdb_connection = None
_connection_lock = threading.Lock()


def get_duckdb_connection():
    """Get or create global DuckDB connection in a thread-safe manner.

    Use a file-backed database so multiple sandboxes/process contexts share the same state.
    Path can be overridden via DUCKDB_PATH environment variable.
    """
    global _duckdb_connection

    # Determine persistent DB path
    db_path = os.getenv("DUCKDB_PATH") or os.path.join("uploads", ".cache", "duckdb", "agent_analysis.duckdb")
    Path(os.path.dirname(db_path)).mkdir(parents=True, exist_ok=True)

    # Double-checked locking pattern for thread safety
    if _duckdb_connection is None:
        with _connection_lock:
            if _duckdb_connection is None:
                _duckdb_connection = duckdb.connect(db_path)
                logger.info(f"Created new DuckDB connection at {db_path}")

    return _duckdb_connection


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

        normalized_file_ids: list[str] = []
        for raw_file_id in file_ids:
            if not isinstance(raw_file_id, str):
                raise ValueError("file_ids entries must be strings")
            file_id = raw_file_id.strip()
            if not file_id:
                raise ValueError("file_ids cannot contain empty values")
            normalized_file_ids.append(file_id)

        conn = get_duckdb_connection()
        loaded_tables = []
        total_rows = 0
        table_info = {}
        safe_prefix = _sanitize_identifier(table_prefix)

        # Fetch all attachments concurrently
        attachment_results = await asyncio.gather(
            *(get_attachment_content(fid) for fid in normalized_file_ids),
            return_exceptions=True,
        )
        attachments: list[dict[str, Any]] = []
        for file_id, result in zip(normalized_file_ids, attachment_results, strict=True):
            if isinstance(result, Exception):
                raise result
            if not result:
                raise ValueError(f"Attachment not found: {file_id}")
            attachments.append(result)

        # Load into DuckDB sequentially (single-connection DB)
        for i, (file_id, attachment) in enumerate(zip(normalized_file_ids, attachments, strict=True)):
            metadata = attachment["metadata"]
            file_name = metadata.get("original_name")
            file_type = metadata.get("file_type")
            file_path = metadata.get("file_path")
            if not isinstance(file_name, str) or not file_name:
                raise ValueError(f"Attachment metadata missing original_name: {file_id}")
            if not isinstance(file_type, str) or not file_type:
                raise ValueError(f"Attachment metadata missing file_type: {file_id}")
            if not isinstance(file_path, str) or not file_path:
                raise ValueError(f"Attachment metadata missing file_path: {file_id}")

            # Generate table name with sanitized prefix
            table_name = f"{safe_prefix}_{i + 1}"

            logger.info(f"Loading {file_name} ({file_type}) into table '{table_name}'")

            try:
                # Load based on file type
                if file_type == ".csv":
                    # Use DuckDB's native CSV reader for better performance
                    conn.execute(
                        f"""
                        CREATE OR REPLACE TABLE {table_name} AS
                        SELECT * FROM read_csv_auto('{file_path}')
                    """
                    )

                elif file_type == ".json":
                    # Load JSON through pandas
                    df = pd.read_json(file_path)
                    conn.register(table_name, df)

                elif file_type in [".xlsx", ".xls"]:
                    # Load Excel through pandas
                    df = pd.read_excel(file_path)
                    conn.register(table_name, df)

                else:
                    raise ValueError(f"Unsupported file type for data loading: {file_type}")

                # Get table information
                row_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                columns = [col[0] for col in conn.execute(f"DESCRIBE {table_name}").fetchall()]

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

            except Exception as e:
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

    except Exception as e:
        logger.error(f"Error in load_data: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Failed to load data: {str(e)}",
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
            # Get schema information
            columns_info = conn.execute(f"DESCRIBE {table_name}").fetchall()
            row_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]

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

    except (OSError, RuntimeError, ValueError) as e:
        logger.error(f"Error in list_tables: {e}")
        return {
            "status": "error",
            "message": f"Failed to list tables: {str(e)}",
            "tables": [],
            "schemas": {},
        }
