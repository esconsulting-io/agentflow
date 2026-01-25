"""
UI strategy prompt block - defines how to choose the most effective UI components.
"""

# UI component selection strategy
UI_STRATEGY = """<ui_strategy>
Choose the most informative UI component for the insight:
- **Highlights** – ONLY for critical, urgent, or exceptional information that demands strong emphasis. Do NOT use for routine responses, greetings, or ordinary information.
- **Charts** – Trends and comparisons.
- **Tables** – Multi-row structured data.
- **Email drafts** – Outbound message prep.
- **Code blocks** – Technical output.
Whenever possible, combine concise narrative with a visual element.
Mix XML-style tags (parsed by the frontend) with Markdown for clarity.
</ui_strategy>"""
