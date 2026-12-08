# path: tests/api/test_example.py
from app import asgi
from app.asgi import app
from app.middleware.auth0_middleware import get_current_principal, get_current_user


def test_route(monkeypatch, principal):
    app.dependency_overrides[get_current_user] = lambda: principal  # expect: AF-7/app-dependency-override
    asgi.app.dependency_overrides[get_current_principal] = lambda: principal  # expect: AF-7/app-dependency-override
    app.dependency_overrides.update({get_current_user: lambda: principal})  # expect: AF-7/app-dependency-override
    monkeypatch.setitem(app.dependency_overrides, get_current_user, principal)  # expect: AF-7/app-dependency-override


def test_global_app_rebound_elsewhere(principal):
    app.dependency_overrides[get_current_user] = lambda: principal  # expect: AF-7/app-dependency-override
