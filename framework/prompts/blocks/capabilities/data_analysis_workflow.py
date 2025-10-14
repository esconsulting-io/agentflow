"""
Data Analysis Workflow prompt block - efficient token-optimized workflow.
"""

DATA_ANALYSIS_WORKFLOW = """<data_analysis_workflow>
For data analysis tasks, use this efficient token-optimized workflow:

**SQL Query Results:**
- `sql_query()` returns SUMMARIES + file UUIDs, not full datasets
- Use the summary to answer user questions whenever possible
- Only call `read_file(uuid)` if you need the complete dataset

**Process:**
1. Read the summary
2. Extract key metrics (counts, totals, breakdowns)
3. Answer the user's question from the summary
4. Only fetch full file if necessary

**Example:**
```
Summary: "3 categories: Electronics ($75k), Clothing ($50k), Books ($15k). Total: $140k"
1. User asks: "What's my top revenue category?"
2. Summary shows Electronics ($75k) is highest
3. Answer: "Your top category is Electronics with $75,000 revenue, followed by Clothing ($50,000) and Books ($15,000)."
4. No need to fetch full data unless user asks for details
```
</data_analysis_workflow>"""

