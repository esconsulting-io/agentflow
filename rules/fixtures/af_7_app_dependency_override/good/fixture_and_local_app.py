# path: tests/api/test_example.py
from fastapi import FastAPI

from agentflow_core.app.middleware.auth import get_current_user


async def test_route(api_client, admin_principal, app_dependency_overrides):
    app_dependency_overrides[get_current_user] = lambda: admin_principal
    client = api_client(principal=admin_principal)
    assert (await client.get("/api/v1/agents")).status_code == 200


def test_local_app(principal):
    app = FastAPI()
    app.dependency_overrides[get_current_user] = lambda: principal


def _viewer_app():
    return FastAPI()


def test_built_app(principal):
    from agentflow_core.app.asgi import app as _unused  # noqa: F401

    app = _viewer_app()
    app.dependency_overrides[get_current_user] = lambda: principal


def test_client_of_a_built_app(client, principal):
    client.app.dependency_overrides[get_current_user] = lambda: principal


def test_harness_client_app(harness, principal):
    harness.client.app.dependency_overrides[get_current_user] = lambda: principal
