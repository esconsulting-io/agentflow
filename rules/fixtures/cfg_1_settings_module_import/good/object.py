from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import settings

TIMEOUT = settings.REQUEST_TIMEOUT_SECONDS
TOKEN = envvars.GITHUB_TOKEN.get()
