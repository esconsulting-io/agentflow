# path: tests/api/conftest.py
from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_user


def install(principal):
    app.dependency_overrides[get_current_user] = lambda: principal
