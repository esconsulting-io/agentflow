from agentflow_core.config.settings import _int_env

LIMIT = _int_env("LIMIT", 10, ge=1)
COUNT = int("3")
