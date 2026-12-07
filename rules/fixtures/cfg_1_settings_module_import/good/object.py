from config import environment as envvars
from config.settings import settings

TIMEOUT = settings.REQUEST_TIMEOUT_SECONDS
TOKEN = envvars.GITHUB_TOKEN.get()
