"""User-correctable conflicts between a requested agent configuration and its catalog."""


class AgentConfigurationConflict(ValueError):
    """A requested name, relationship, model or resource is unavailable."""


class AgentNotAssignableError(AgentConfigurationConflict):
    """An agent implementation cannot execute as a delegated child."""


class AgentConfigurationTargetMissing(LookupError):
    """A named parent or clone source disappeared before the configuration write."""
