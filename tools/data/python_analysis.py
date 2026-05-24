"""
Python Analysis Tool

Execute Python code for data analysis in a secure sandboxed environment.
Leverages the existing WASM/RestrictedPython infrastructure for safety.
"""

import ast
import json
import re
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.tools.secure_executor import SecureExecutor
from framework.utils.validation import require_int_range
from tools.data.load_data import quote_duckdb_identifier, require_duckdb_identifier

logger = get_logger()

# Security settings
MAX_EXECUTION_TIME = 30  # seconds
MAX_CODE_CHARS = 200_000
MAX_OUTPUT_CHARS = 100_000
MAX_RESULT_CHARS = 100_000
ALLOWED_IMPORTS: tuple[str, ...] = (
    "pandas",
    "numpy",
    "math",
    "statistics",
    "datetime",
    "json",
    "random",
    "re",
    "collections",
    "functools",
    "itertools",
    "operator",
    "decimal",
    "fractions",
    "string",
)


def _error_payload(message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "message": redact_text(message, max_chars=1000),
    }


def _validate_output_limit(value: int) -> int:
    return require_int_range(value, minimum=1, maximum=MAX_OUTPUT_CHARS, field_name="max_output_chars")


def _validate_table_name(table_name: str | None) -> str | None:
    if table_name is None:
        return None
    try:
        return require_duckdb_identifier(table_name, field_name="table_name")
    except ValueError as exc:
        if "must be a string" in str(exc):
            raise ValueError("table_name must be a string") from exc
        if "unpadded" in str(exc):
            raise ValueError("table_name must be a canonical, unpadded DuckDB identifier created by load_data") from exc
        if "bare DuckDB identifier" in str(exc):
            raise ValueError("table_name must be a bare DuckDB identifier created by load_data") from exc
        raise ValueError("table_name must be a canonical, unpadded DuckDB identifier created by load_data") from exc


def _bound_output(text: str, max_output_chars: int) -> tuple[str, bool]:
    truncated = len(text) > max_output_chars
    return redact_text(text, max_chars=max_output_chars), truncated


def _bound_result(value: Any) -> Any:
    if isinstance(value, dict) and value.get("truncated") is True:
        return value
    try:
        encoded = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        encoded = str(value)
    if len(encoded) <= MAX_RESULT_CHARS:
        return value
    return {
        "truncated": True,
        "original_type": type(value).__name__,
        "preview": redact_text(encoded, max_chars=MAX_RESULT_CHARS),
        "omitted_chars": len(encoded) - MAX_RESULT_CHARS,
    }


def _stdout_fields(stdout: str, *, truncated: bool, max_output_chars: int) -> dict[str, Any]:
    if not stdout and not truncated:
        return {}
    payload: dict[str, Any] = {"stdout": stdout}
    if truncated:
        payload["stdout_truncated"] = True
        payload["stdout_char_limit"] = max_output_chars
    return payload


def _execution_output_text(execution_result: Any) -> str:
    output = getattr(execution_result, "output", "") or ""
    if output:
        return output
    returned = getattr(execution_result, "result", None)
    if isinstance(returned, str):
        return returned
    if returned is not None:
        return json.dumps(returned, ensure_ascii=False, default=str)
    return ""


# @tool(
#     agent=MAIN_AGENT_NAME,
#     name="python_analysis",
#     label="Python Analysis",
#     description=(
#         "Execute Python code for data analysis in a secure sandbox. "
#         "Access loaded DuckDB tables as pandas DataFrames."
#     ),
#     tags=["data", "python", "analysis", "sandbox"],
#     group="data_analysis",
#     icon="python_brand",
# )
def python_analysis(
    code: str,
    table_name: str | None = None,
    max_output_chars: int = 50_000,
) -> dict[str, Any]:
    """
    Execute Python code for data analysis in a secure environment.

    Args:
        code: Python code to execute (must be valid Python)
        table_name: Name of DuckDB table to load as 'df' variable (optional)
        max_output_chars: Maximum stdout characters to return.

    Returns:
        Dictionary with status, structured result, stdout, and execution metadata.

    Examples:
        >>> python_analysis('''
        ... import pandas as pd
        ... result = df.describe()
        ... print(result)
        ... ''', table_name="data_1")
        {
            "status": "success",
            "stdout": "...",
            "result": {...}
        }

        >>> python_analysis('''
        ... result = {"columns": list(df.columns), "rows": len(df)}
        ... ''', table_name="data_1")
    """
    try:
        max_output_chars = _validate_output_limit(max_output_chars)
        if not isinstance(code, str) or not code.strip():
            return _error_payload("code must be a non-empty Python string")
        if len(code) > MAX_CODE_CHARS:
            return _error_payload(f"code exceeds the {MAX_CODE_CHARS} character limit")
        table_name = _validate_table_name(table_name)

        # Validate imports from AST to prevent import bypasses.
        try:
            parsed_tree = ast.parse(code)
        except SyntaxError:
            parsed_tree = None

        if parsed_tree is not None:
            for node in ast.walk(parsed_tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if not _is_allowed_import(alias.name):
                            return {
                                "status": "error",
                                "message": f"Import '{alias.name}' is not allowed in python_analysis.",
                            }
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        return {
                            "status": "error",
                            "message": "Relative imports are not allowed in python_analysis.",
                        }
                    module_name = node.module or ""
                    if not _is_allowed_import(module_name):
                        module_label = module_name or "<empty module>"
                        return {
                            "status": "error",
                            "message": f"Import '{module_label}' is not allowed in python_analysis.",
                        }

        # Remove comments and strings to avoid false positives
        code_clean = re.sub(r"#.*?$", "", code, flags=re.MULTILINE)  # Remove comments
        code_clean = re.sub(r'(["\']).*?\1', "", code_clean)  # Remove string literals
        code_clean = code_clean.lower()

        # Comprehensive dangerous patterns - using regex for better detection
        dangerous_patterns = [
            r"\bimport\s+os\b",
            r"\bimport\s+sys\b",
            r"\bimport\s+subprocess\b",
            r"\bfrom\s+os\b",
            r"\bfrom\s+sys\b",
            r"\bfrom\s+subprocess\b",
            r"\bexec\s*\(",
            r"\beval\s*\(",
            r"\b__import__\s*\(",
            r"\bopen\s*\(",
            r"\bfile\s*\(",
            r"\b__builtins__\b",
            r"\b__globals__\b",
            r"\b__locals__\b",
        ]

        # Check for dangerous patterns
        for pattern in dangerous_patterns:
            if re.search(pattern, code_clean):
                return {
                    "status": "error",
                    "message": (
                        "Potentially unsafe code detected. Only safe data analysis "
                        f"imports ({', '.join(ALLOWED_IMPORTS)}) are allowed."
                    ),
                }

        # Prepare execution environment
        execution_code = _prepare_python_execution_code(code, table_name)

        # Use the production sandbox when available; RestrictedPython remains
        # the dev/test fallback configured by SecureExecutor.
        executor = SecureExecutor(timeout=MAX_EXECUTION_TIME, mode="auto")

        # Execute code securely
        logger.info(f"Executing Python analysis code{(' with table ' + table_name) if table_name else ''}")

        try:
            result = executor.execute_securely(
                code=execution_code, function_name="execute_analysis", args=(), kwargs={}
            )
        except Exception as exc:  # noqa: BLE001 - sandbox backends raise package-specific execution errors
            safe_error = redact_text(str(exc), max_chars=1000)
            return _error_payload(f"Python execution failed: {safe_error}")

        if not result.success:
            output_text, truncated = _bound_output(result.output or "", max_output_chars)
            payload = {
                "status": "error",
                "message": redact_text(f"Python execution failed: {result.error}", max_chars=1000),
                "execution_time": result.execution_time,
            }
            payload.update(_stdout_fields(output_text, truncated=truncated, max_output_chars=max_output_chars))
            return payload

        # Try to parse the last line as JSON result
        final_result = None
        raw_output = _execution_output_text(result).strip()
        output_lines = raw_output.split("\n") if raw_output else []
        if output_lines:
            # Parse last JSON blob (SecureExecutor already prints json.dumps(result))
            json_tail = output_lines[-1]
            if len(json_tail) > MAX_RESULT_CHARS:
                final_result = {
                    "truncated": True,
                    "original_type": "json",
                    "preview": redact_text(json_tail, max_chars=MAX_RESULT_CHARS),
                    "omitted_chars": len(json_tail) - MAX_RESULT_CHARS,
                }
            else:
                try:
                    final_result = json.loads(json_tail)
                except (json.JSONDecodeError, ValueError):
                    final_result = None

        # If the returned object indicates error, reflect that in status
        if isinstance(final_result, dict) and final_result.get("error"):
            stdout_text = "\n".join(list(output_lines[:-1]))
            stdout_text, truncated = _bound_output(stdout_text, max_output_chars)
            payload = {
                "status": "error",
                "message": redact_text(
                    f"Analysis execution failed: {final_result.get('error')}",
                    max_chars=1000,
                ),
                "execution_time": result.execution_time,
            }
            if table_name:
                payload["table_used"] = table_name
            payload.update(_stdout_fields(stdout_text, truncated=truncated, max_output_chars=max_output_chars))
            return payload

        # Build success payload
        stdout_text = "\n".join(list(output_lines[:-1])) if len(output_lines) > 1 else ""
        stdout_text, truncated = _bound_output(stdout_text, max_output_chars)

        payload = {
            "status": "success",
            "result": _bound_result(final_result),
            "execution_time": result.execution_time,
            "message": f"Python analysis completed successfully in {result.execution_time:.3f}s",
        }
        if table_name:
            payload["table_used"] = table_name
        payload.update(_stdout_fields(stdout_text, truncated=truncated, max_output_chars=max_output_chars))

        return payload

    except (RuntimeError, ValueError, OSError) as e:
        safe_error = redact_text(str(e), max_chars=1000)
        logger.error(f"Error in python_analysis: {safe_error}")
        return _error_payload(f"Analysis execution failed: {safe_error}")


def _is_allowed_import(module_name: str) -> bool:
    if not module_name:
        return False
    return module_name in ALLOWED_IMPORTS


def _prepare_python_execution_code(code: str, table_name: str | None) -> str:
    """
    Prepare Python code for secure execution with proper setup.
    """
    setup_code = """
import json
import math
import statistics
from datetime import datetime, timedelta

def execute_analysis():
    try:
        # Global variables for user code
        result = None
        df = None
        output = None
        output_data = {}

"""

    # Add table loading if specified
    if table_name:
        table_identifier = quote_duckdb_identifier(table_name)
        setup_code += f"""
        # Load table from DuckDB as DataFrame using shared connection
        try:
            from tools.data.load_data import get_duckdb_connection
            conn_shared = get_duckdb_connection()
            df = conn_shared.execute("SELECT * FROM {table_identifier}").fetchdf()
            print(f"Loaded table '{table_name}': {{len(df):,}} rows, {{len(df.columns)}} columns")
        except Exception as e:
            print(f"Error loading table '{table_name}': {{e}}")
            return {{"error": f"Could not load table '{table_name}': {{str(e)}}"}}

"""

    # Add user code (indented)
    user_code_lines = code.strip().split("\n")
    indented_user_code = "\n".join("        " + line for line in user_code_lines)

    setup_code += f"""
        # User analysis code
{indented_user_code}

        # Capture any variables named 'result' or 'output'
        if result is None:
            try:
                result = out
            except NameError:
                pass
        if result is not None:
            output_data['result'] = result
        if output is not None:
            output_data['output'] = output
        if df is not None and hasattr(df, 'to_dict'):
            # Include basic info about the DataFrame
            output_data['dataframe_info'] = {{
                'shape': df.shape,
                'columns': list(df.columns),
                'dtypes': df.dtypes.astype(str).to_dict()
            }}

        # Return structured output
        return output_data

    except Exception as e:
        import traceback
        # Use simple string representation to avoid RestrictedPython restrictions
        error_str = str(e)
        if "KeyError" in traceback.format_exc():
            error_msg = f"KeyError: {{error_str}}"
        else:
            error_msg = f"Error: {{error_str}}"
        stack_trace = traceback.format_exc()
        print(f"Error during analysis: {{error_msg}}")
        print(f"Stack trace: {{stack_trace}}")
        return {{"error": error_msg, "traceback": stack_trace}}

"""

    return setup_code


# @tool(
#     agent=MAIN_AGENT_NAME,
#     name="python_stats",
#     label="Python Statistics",
#     description="Generate comprehensive statistical analysis of a dataset using Python.",
#     tags=["data", "statistics", "python", "analysis"],
#     group="data_analysis",
#     icon="python_brand",
# )
def python_stats(
    table_name: str, columns: list[str] | None = None, include_correlations: bool = True
) -> dict[str, Any]:
    """
    Generate comprehensive statistical analysis of a dataset.

    Args:
        table_name: Name of the table to analyze
        columns: Specific columns to analyze (default: all numeric columns)
        include_correlations: Whether to include correlation analysis

    Returns:
        Dictionary with comprehensive statistical analysis

    Examples:
        >>> python_stats("data_1", columns=["price", "quantity"])
        {
            "descriptive_stats": {...},
            "correlations": {...}
        }
    """

    # Build analysis code
    analysis_code = "import numpy as np\n\n"
    if columns:
        columns_filter = f"[{', '.join(repr(col) for col in columns)}]"
        analysis_code += f"""
# Filter to specified columns
if df is not None:
    available_cols = [col for col in {columns_filter} if col in df.columns]
    df_analysis = df[available_cols]
else:
    df_analysis = df
"""
    else:
        analysis_code += """
# Use all numeric columns
if df is not None:
    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    df_analysis = df[numeric_cols] if numeric_cols else df
else:
    df_analysis = df
"""

    analysis_code += """
# Generate comprehensive statistics
if df_analysis is not None and not df_analysis.empty:
    stats_result = {}

    # Basic descriptive statistics
    stats_result['descriptive_stats'] = df_analysis.describe().to_dict()

    # Data types and missing values
    stats_result['data_info'] = {
        'dtypes': df_analysis.dtypes.astype(str).to_dict(),
        'missing_values': df_analysis.isnull().sum().to_dict(),
        'missing_percentages': (df_analysis.isnull().sum() / len(df_analysis) * 100).to_dict()
    }

    # Shape information
    stats_result['shape'] = {
        'rows': len(df_analysis),
        'columns': len(df_analysis.columns),
        'total_cells': len(df_analysis) * len(df_analysis.columns)
    }
"""

    if include_correlations:
        analysis_code += """
    # Correlation analysis (only for numeric columns)
    numeric_df = df_analysis.select_dtypes(include=[np.number])
    if len(numeric_df.columns) > 1:
        stats_result['correlations'] = numeric_df.corr().to_dict()
    else:
        stats_result['correlations'] = "Not enough numeric columns for correlation analysis"
"""

    analysis_code += """
    # Ensure correlations key present for downstream consumers
    if 'correlations' not in stats_result:
        try:
            numeric_df2 = df_analysis.select_dtypes(include=[np.number])
            if len(numeric_df2.columns) > 1:
                stats_result['correlations'] = numeric_df2.corr().to_dict()
            else:
                stats_result['correlations'] = {}
        except Exception:
            stats_result['correlations'] = {}

    result = stats_result
else:
    result = {"error": "No data available for analysis"}
"""

    resp = python_analysis(code=analysis_code, table_name=table_name)
    if isinstance(resp, dict) and resp.get("status") == "success":
        inner = resp.get("result")
        if isinstance(inner, dict) and isinstance(inner.get("result"), dict):
            resp = {**resp, "result": inner["result"]}
    return resp
