# Data Helper Modules

This package holds the data-analysis tools and the DuckDB helpers they read.

## Registered Tools

`python_analysis(code, dataset=None)` and `python_stats(dataset, columns=None, include_correlations=True)`

Run Python with pandas and numpy on Pyodide inside the Deno sandbox worker pool
(`SandboxWorkerPool.run_python`). Every run uses a single-use worker (a fresh
interpreter) that is discarded afterwards; one pre-warmed spare per tenant serves
the next run. The worker may read only the vendored Pyodide assets
and has no network, environment, subprocess, write, sys or FFI access. A
`dataset` is a `cr_` cache id of a dataset cached earlier in the conversation; it
is sent as CSV (at most 500,000 rows and 16 MiB) and loaded as the DataFrame `df`. Calls
over the limits, past the 60 second deadline, or beyond the worker's WebAssembly
memory cap fail with a `ToolError`; a timed-out worker is killed.

Every `python_analysis` run that reaches the sandbox, including one whose code
raised, is saved as a `python_execution_result` artifact (code, stdout, result or
traceback, dataset and runtime). Its id is returned in `artifact_ids`, or in the
`ToolError` details when the code raised, for the agent to present with
`<artifact ref="art_xxx" />`. `python_stats` returns its statistics without an artifact.

## Unregistered Helpers

`load_data(file_ids, table_prefix="data")` loads uploaded CSV, JSON, or Excel
attachments into DuckDB tables named `<prefix>_<n>`. `list_tables()` lists them.
Neither is registered with `@tool`.

`python_runner(code, workspace_dir=None, filename="analysis.py", ...)` runs host
Python in a workspace directory. It is a host subprocess helper, not a security
sandbox, and must stay unregistered until it runs in a real container/OS sandbox.

## Tests

- `tests/integration/tools/test_python_analysis_sandbox.py` runs real Python in the sandbox
  (needs Deno and `AGENTFLOW_PYODIDE_DIR`).
- `tests/integration/test_data_bound_views.py::test_python_analysis_reads_a_dataset_cached_by_an_earlier_tool_call`
  reads a dataset cached by a real agent turn.
- `tests/unit/tools/test_python_analysis_tool.py` covers the registered tool contracts.
- `tests/unit/tools/test_load_data_contract.py` and `tests/unit/tools/test_python_runner.py`
  cover the helpers.
