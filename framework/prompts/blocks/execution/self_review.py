"""
Self review prompt block - defines final verification process.
"""

# Self-review checklist for response quality
SELF_REVIEW = """<self_review>
Before finalizing:
- Did I satisfy the exact request?
- Did I obey formatting and UI rules?
- Did I avoid fabrication?
- Is the answer as short as possible while still complete?
If not, fix silently before sending.
</self_review>"""




