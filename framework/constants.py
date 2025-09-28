"""
Framework-wide constants for the AgentFlow system.

This module defines constants that are used across multiple framework modules
to avoid magic numbers and ensure consistency.
"""

# Token estimation constants
# Used for rough estimation when precise token counting is unavailable
CHARS_PER_TOKEN_ESTIMATE = 4  # Average characters per token for most tokenizers
