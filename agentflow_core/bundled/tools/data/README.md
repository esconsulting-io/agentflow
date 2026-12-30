# Data Helper Modules

This package holds the data-analysis tools and an unregistered host Python helper.

## Registered Tools

`execute_code(language, code, dataset=None)` and `python_stats(dataset, columns=None, include_correlations=True)`

Use `language="javascript"` for synchronous JavaScript in a fresh SugarBun worker with no toolkit,
host bridge or permission grants. Cached data arrives as a JSON array of objects named `rows`.
Use `console.log` and assign a JSON value to the predeclared `result`. The same row and byte limits
apply to JSON as to CSV. Each worker is capped at 256 MiB and discarded after its call.

Use `language="python"` to run Python with pandas and numpy on Pyodide inside the SugarBun sandbox worker pool
(`SandboxWorkerPool.run_python`). Every run uses a single-use worker (a fresh
interpreter) that is discarded afterwards; one pre-warmed spare per tenant serves
the next run. The worker may read only the vendored Pyodide assets
and has no network, environment, subprocess or write access. A
`dataset` is a `cr_` cache id of a dataset cached earlier in the conversation; it
is sent as CSV (at most 500,000 rows and 16 MiB) and loaded as the DataFrame `df`. Calls
over the limits, past the 60 second deadline, or beyond the worker's WebAssembly
memory cap fail with a `ToolError`; a timed-out worker is killed.

Every `execute_code` run that reaches the sandbox, including one whose code
raised, is saved as a `code_execution_result` artifact (code, stdout, result or
traceback, dataset and runtime). Its id is returned in `artifact_ids`, or in the
`ToolError` details when the code raised, for the agent to present with
`<artifact ref="art_xxx" />`. `python_stats` returns its statistics without an artifact.

## Tests

- `tests/integration/tools/test_python_analysis_sandbox.py` runs Python and JavaScript in the sandbox
  (needs SugarBun and `AGENTFLOW_PYODIDE_DIR`).
- `tests/integration/test_data_bound_views.py::test_execute_code_reads_a_dataset_cached_by_an_earlier_tool_call`
  reads a dataset cached by a real agent turn.
- `tests/unit/tools/test_python_analysis_tool.py` covers the registered tool contracts.
