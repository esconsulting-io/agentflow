"""
Context block modules — auto-discovered at startup.

Each module in this package defines ``@context_block`` decorated functions
that produce prompt text for agent system messages. The discovery system
imports every module here, triggering decorator registration.
"""
