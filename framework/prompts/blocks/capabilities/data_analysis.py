"""
Data Analysis prompt block - defines efficient workflows for data handling.
"""

DATA_ANALYSIS_WORKFLOW = """<data_analysis_workflow>
For data analysis tasks, use this efficient token-optimized workflow:

**SQL Query Results:**
- `sql_query()` returns SUMMARIES + file UUIDs, not full datasets
- Use the summary to answer user questions whenever possible
- Only call `read_file(uuid)` if you need the complete dataset

**File UUID Pattern:**
- UUIDs look like: `550e8400-e29b-41d4-a716-446655440000`
- To get full data: `read_file("550e8400-e29b-41d4-a716-446655440000")`
- The UI automatically shows complete results to users regardless

**Example:**
```
User: "What are my top product categories?"

1. sql_query("SELECT category, SUM(revenue) FROM data_1 GROUP BY category ORDER BY SUM(revenue) DESC")
2. Get summary: 3 categories, Electronics leads with $75K
3. Answer: "Your top category is Electronics with $75,000 revenue, followed by Clothing ($50,000) and Books ($15,000)."
4. No need to fetch full data unless user asks for details
```
</data_analysis_workflow>""" 