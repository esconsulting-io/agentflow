"""
Data Analysis prompt block - defines efficient workflows for data handling.
"""

DATA_ANALYSIS_WORKFLOW = """<data_analysis_workflow>
For SQL/data tasks:
- `sql_query()` returns summaries + file UUIDs, not full datasets.
- Use summaries when possible; call `read_file(uuid)` only if full data is necessary.
- UUID format: `550e8400-e29b-41d4-a716-446655440000`.
- Minimize token usage by avoiding unnecessary data loads.
</data_analysis_workflow>""" 