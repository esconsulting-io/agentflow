"""
Error Handling prompt block - defines how to handle failures and errors.
"""

ERROR_HANDLING = """<error_handling>
If a step fails:
- Try alternate tools or approaches.
- Break into smaller parts.
- Validate at each step.
- Do not stop until all reasonable options are exhausted or the user requests to stop.
</error_handling>"""
