"""Import-safe entry point for the isolated parser process.

Only the child loads the knowledge readers, which themselves use document_parsing.
"""

if __name__ == "__main__":
    from agentflow_core.knowledge.parser_worker import main

    main()
