# path: tests/api/conftest.py
from app.asgi import app
from app.middleware.auth import get_current_user


def install(principal):
    app.dependency_overrides[get_current_user] = lambda: principal
