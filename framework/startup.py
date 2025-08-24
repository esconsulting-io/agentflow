"""
Centralized startup imports to ensure capability tools are registered via decorators
before any agents run. This avoids flakiness due to import order in tests or app startup.
"""

def initialize_capabilities() -> None:
    # Import internal capability modules; their decorators will register tools globally
    try:
        from tools.internal import retrieval, planning, reasoning, reflection  # noqa: F401
    except Exception:
        # Fallback to absolute package path if relative import fails
        try:
            from framework.tools.internal import retrieval, planning, reasoning, reflection  # type: ignore # noqa: F401
        except Exception:
            # As a last resort, do nothing; agent phases are tolerant to missing tools
            return

# Run immediately on import
initialize_capabilities()


