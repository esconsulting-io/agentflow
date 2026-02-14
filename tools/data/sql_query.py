# """
# SQL Query Tool

# Execute SQL queries on DuckDB tables created from uploaded files.
# Returns smart summaries + file references to minimize token usage.
# """

# import os
# import time
# import uuid
# from pathlib import Path
# from typing import Any, Literal

# from config.settings import MASTER_AGENT_NAME
# from framework.database.connection import get_current_tenant
# from framework.decorators import tool
# from framework.logging.enhanced_logger import get_logger
# from framework.services.s3_service import get_s3_service
# from tools.data.load_data import get_duckdb_connection

# logger = get_logger()

# # Query result limits and storage
# MAX_RESULT_ROWS = 1000
# MAX_QUERY_TIME = 30  # seconds
# RESULTS_DIR = "uploads/query_results"  # Local storage, ready for S3 later


# def ensure_results_directory() -> str:
#     """Ensure query results directory exists and return path."""
#     results_path = Path(RESULTS_DIR)
#     results_path.mkdir(parents=True, exist_ok=True)
#     return str(results_path)


# async def save_query_result(df, query: str, format: Literal["json", "csv"] = "json") -> dict[str, Any] | None:
#     """
#     Save query results to file and return file info + summary.
#     Now includes S3 integration for cloud storage.
#     """
#     try:
#         # Generate UUID for this result
#         result_uuid = str(uuid.uuid4())

#         # Ensure directory exists
#         results_dir = ensure_results_directory()

#         # Save to file
#         if format == "json":
#             file_path = os.path.join(results_dir, f"{result_uuid}.json")
#             df.to_json(file_path, orient="records", indent=2)
#         else:  # Default to CSV
#             file_path = os.path.join(results_dir, f"{result_uuid}.csv")
#             df.to_csv(file_path, index=False)

#         # Upload to S3 if tenant context available
#         s3_key = None
#         tenant = get_current_tenant()
#         if tenant:
#             try:
#                 s3_service = get_s3_service(tenant)
#                 s3_key = await s3_service.upload_file(
#                     file_path,
#                     "query_results",
#                     f"{result_uuid}.{format}",
#                     metadata={
#                         "result_uuid": result_uuid,
#                         "query_hash": str(hash(query)),
#                         "format": format,
#                         "row_count": str(len(df)),
#                         "column_count": str(len(df.columns)),
#                     },
#                 )
#                 logger.info(f"Uploaded query result to S3: {s3_key}")
#             except Exception as e:
#                 logger.warning(f"Failed to upload query result to S3: {e}")

#         # Generate summary for agent
#         row_count = len(df)
#         col_count = len(df.columns)
#         columns = list(df.columns)

#         # Sample data (first few rows for agent context)
#         sample_size = min(3, row_count)
#         sample_data = df.head(sample_size).to_dict("records") if row_count > 0 else []

#         # Basic statistics for numeric columns
#         numeric_cols = df.select_dtypes(include=["number"]).columns.tolist()
#         stats_summary = {}
#         if numeric_cols:
#             for col in numeric_cols[:3]:  # Limit to first 3 numeric columns
#                 stats_summary[col] = {
#                     "min": float(df[col].min()),
#                     "max": float(df[col].max()),
#                     "mean": float(df[col].mean()),
#                 }

#         file_info = {
#             "uuid": result_uuid,
#             "file_path": file_path,
#             "format": format,
#             "size_bytes": os.path.getsize(file_path),
#             "created_at": time.time(),
#             "s3_key": s3_key,  # Include S3 key if available
#         }

#         summary = {
#             "row_count": row_count,
#             "column_count": col_count,
#             "columns": columns,
#             "sample_data": sample_data,
#             "numeric_stats": stats_summary,
#             "query": (query[:200] + "..." if len(query) > 200 else query),  # Truncate long queries
#         }

#         logger.info(f"Saved query result to {file_path} with UUID {result_uuid}")

#         return {"file_info": file_info, "summary": summary}

#     except Exception as e:
#         logger.error(f"Failed to save query result: {e}")
#         return None


# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="sql_query",
#     icon="duckdb",
#     description="Execute SQL queries on loaded DuckDB tables. Saves large results and uploads to S3 when configured; returns a UUID (use read_file(uuid)).",
#     tags=["data", "sql", "duckdb", "query"],
#     group="data_analysis",
# )
# async def sql_query(query: str, limit: int | None = 100, save_results: bool = True) -> dict[str, Any]:
#     """
#     Execute a SQL query on DuckDB tables.

#     Args:
#         query: SQL query to execute (SELECT statements only for safety)
#         limit: Maximum number of rows to return (default: 100, max: 1000)
#         save_results: Whether to save full results to file (default: True)

#     Returns:
#         Dictionary with result summary and file UUID (if saved)

#     Examples:
#         >>> sql_query("SELECT * FROM data_1 LIMIT 5")
#         {
#             "status": "success",
#             "summary": {
#                 "row_count": 5,
#                 "columns": ["id", "name", "price"],
#                 "sample_data": [{"id": 1, "name": "Phone", "price": 299}]
#             },
#             "file_uuid": "550e8400-e29b-41d4-a716-446655440000",
#             "message": "Query executed successfully. 5 rows saved to file. Use read_file('550e8400-e29b-41d4-a716-446655440000') for full results."
#         }

#         >>> sql_query("SELECT category, COUNT(*) as count FROM data_1 GROUP BY category")
#         {
#             "status": "success",
#             "summary": {
#                 "row_count": 3,
#                 "columns": ["category", "count"],
#                 "sample_data": [{"category": "Electronics", "count": 150}]
#             },
#             "file_uuid": "550e8400-e29b-41d4-a716-446655440001"
#         }
#     """
#     try:
#         conn = get_duckdb_connection()

#         # Validate query safety (only allow SELECT statements)
#         query_upper = query.strip().upper()
#         if not query_upper.startswith("SELECT") and not query_upper.startswith("WITH"):
#             return {
#                 "status": "error",
#                 "message": "Only SELECT queries are allowed for safety. Use 'SELECT ...' or 'WITH ... SELECT ...'",
#                 "summary": None,
#                 "file_uuid": None,
#             }

#         # Validate and apply limit
#         if limit is None:
#             limit = 100
#         limit = min(max(1, limit), MAX_RESULT_ROWS)

#         # Add LIMIT clause if not present
#         if "LIMIT" not in query_upper and limit < MAX_RESULT_ROWS:
#             query = f"{query.rstrip(';')} LIMIT {limit}"

#         logger.info(f"Executing SQL query with limit {limit}")

#         # Execute query
#         start_time = time.time()

#         try:
#             result_df = conn.execute(query).fetchdf()
#             execution_time = time.time() - start_time

#             if execution_time > MAX_QUERY_TIME:
#                 logger.warning(f"Query took {execution_time:.2f}s (longer than {MAX_QUERY_TIME}s)")

#         except Exception as e:
#             return {
#                 "status": "error",
#                 "message": f"SQL execution error: {str(e)}",
#                 "summary": None,
#                 "file_uuid": None,
#                 "suggestion": "Check your SQL syntax and table names. Use list_tables() to see available tables.",
#             }

#         row_count = len(result_df)

#         if row_count == 0:
#             return {
#                 "status": "success",
#                 "message": "Query executed successfully but returned no results.",
#                 "summary": {
#                     "row_count": 0,
#                     "columns": list(result_df.columns),
#                     "sample_data": [],
#                 },
#                 "file_uuid": None,
#             }

#         # Save results and get summary
#         file_uuid = None
#         summary_data = None

#         if save_results:
#             result_info = await save_query_result(result_df, query)
#             if result_info:
#                 file_uuid = result_info["file_info"]["uuid"]
#                 summary_data = result_info["summary"]

#                 return {
#                     "status": "success",
#                     "summary": summary_data,
#                     "file_uuid": file_uuid,
#                     "message": f"Query executed successfully. {row_count:,} rows saved to file. Use read_file('{file_uuid}') for full results if needed.",
#                 }

#         # Fallback: return simple summary without file saving
#         summary_data = {
#             "row_count": row_count,
#             "columns": list(result_df.columns),
#             "sample_data": (result_df.head(3).to_dict("records") if row_count > 0 else []),
#         }

#         return {
#             "status": "success",
#             "summary": summary_data,
#             "file_uuid": None,
#             "message": f"Query executed successfully. Returned {row_count:,} row(s).",
#         }

#     except Exception as e:
#         logger.error(f"Error in sql_query: {e}")
#         return {
#             "status": "error",
#             "message": f"Query execution failed: {str(e)}",
#             "summary": None,
#             "file_uuid": None,
#             "suggestion": "Check your SQL syntax, table names, and column names. Use list_tables() to see available schemas.",
#         }
