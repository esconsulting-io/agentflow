# Data Helper Modules

This package contains Python and DuckDB helpers used by tests and experimental
data-analysis workflows. The functions in this package are not currently
registered with `@tool`, so they are not exposed in agent manifests.

Do not assume these helpers are available to an agent unless a future change
explicitly re-enables the decorators and adds manifest/contract coverage.

## Current Helpers

`load_data(file_ids, table_prefix="data")`

Loads uploaded CSV, JSON, or Excel attachments into DuckDB tables. Table names
are generated as validated `<prefix>_<n>` identifiers. Attachment lookups are
async, and callers must `await load_data(...)`.

`list_tables()`

Lists tables currently available in the shared DuckDB database, including
columns and row counts.

`python_analysis(code, table_name=None, max_output_chars=50000)`

Runs analysis code through `SecureExecutor`. Stdout and diagnostics are bounded
and redacted. Table names must be bare DuckDB identifiers created by `load_data`.
Imports are an exact allowlist for installed/basic analysis modules: pandas,
numpy, math/statistics/datetime/json, and small stdlib helpers such as
collections, itertools, functools, decimal, fractions, random, re, and string.

`python_stats(table_name, columns=None, include_correlations=True)`

Builds a statistical-analysis program and delegates execution to
`python_analysis`.

`python_runner(code, workspace_dir=None, filename="analysis.py", ...)`

Runs host Python in a workspace directory for local file-I/O workflows. It
materializes optional input files inside the selected workspace, executes a
single script with a wall-clock timeout, bounds stdout/stderr, redacts obvious
secrets, and enumerates generated file metadata.

## Important Safety Notes

`python_runner` is a host subprocess helper, not a security sandbox. It should
remain unregistered until it runs in a real container/OS sandbox with scrubbed
environment, network policy, resource limits, and tenant-scoped opaque
workspace IDs.

`python_analysis` relies on `SecureExecutor` and the legacy RestrictedPython
execution path in development/test environments. Customer JavaScript/TypeScript
toolkits use the Deno sandbox runner instead. The explicit
`AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK=true` override can enable the
compatibility path elsewhere, but RestrictedPython must not be treated as a
full isolation boundary for arbitrary production code.

## Tests

Focused unit coverage lives in:

- `tests/unit/tools/test_load_data_contract.py`
- `tests/unit/tools/test_python_analysis_tool.py`
- `tests/unit/tools/test_python_runner.py`

Run the focused slice with:

```bash
uv run pytest tests/unit/tools/test_load_data_contract.py tests/unit/tools/test_python_analysis_tool.py tests/unit/tools/test_python_runner.py -q --no-cov
```
