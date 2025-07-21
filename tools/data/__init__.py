"""
Data Analysis Tools

This package provides tools for ad-hoc data analysis on uploaded files.
Tools leverage DuckDB for SQL queries and sandboxed Python execution for custom analysis.

Key Features:
- Load uploaded files into DuckDB tables
- Execute SQL queries on data 
- Run sandboxed Python analysis scripts
- Generate visualizations (charts, plots)
- Export results in multiple formats

All tools follow the ReAct pattern and integrate with the existing file upload system.
"""

# Tools are auto-discovered via @tool decorators
# No manual imports needed due to automatic tool discovery system 