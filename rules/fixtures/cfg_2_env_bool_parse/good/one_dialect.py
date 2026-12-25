from agentflow_core.config import environment as envvars
from agentflow_core.config.env_types import env_bool

TRACING = env_bool("DD_TRACE_ENABLED", default=False)
MODE = envvars.ENVIRONMENT.get("") == "production"
STATUS = {"status": "true"}["status"] == "true"


def has_endpoint() -> bool:
    return bool(envvars.AURORA_ENDPOINT.get() and envvars.AURORA_USERNAME.get())
