from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

_PREFLIGHT_PROBE = """
import sys
from starlette.testclient import TestClient
from app.asgi import app

client = TestClient(app)
for origin in sys.argv[1:]:
    response = client.options("/health", headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
    print(origin, response.headers.get("access-control-allow-origin") == origin)
"""

_ORIGINS = ("http://localhost:8080", "http://127.0.0.1:5173", "https://app.contoso.example")


def _preflight(regex: str | None, local: bool) -> dict[str, bool]:
    environment = os.environ.copy()
    environment.update(
        PYTHON_DOTENV_DISABLED="1",
        AGENTFLOW_ALLOW_NO_DATABASE="true",
        ENVIRONMENT="development",
        LOCAL_DEVELOPMENT=str(local),
        DEV_AUTH_BYPASS="false",
    )
    environment.pop("CORS_ALLOWED_ORIGINS", None)
    environment.pop("CORS_ALLOWED_ORIGIN_REGEX", None)
    if regex is not None:
        environment["CORS_ALLOWED_ORIGIN_REGEX"] = regex
    result = subprocess.run(
        [sys.executable, "-c", _PREFLIGHT_PROBE, *_ORIGINS],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()[-len(_ORIGINS) :]
    return {origin: allowed == "True" for origin, allowed in (line.split(" ") for line in lines)}


@pytest.mark.protected_behavior("security-0225")
@pytest.mark.parametrize(
    "regex, local, expected",
    [
        (
            None,
            True,
            {"http://localhost:8080": True, "http://127.0.0.1:5173": True, "https://app.contoso.example": False},
        ),
        (None, False, dict.fromkeys(_ORIGINS, False)),
        (
            r"^https://app\.contoso\.example$",
            False,
            {"http://localhost:8080": False, "http://127.0.0.1:5173": False, "https://app.contoso.example": True},
        ),
    ],
)
def test_cors_preflight_allows_only_local_origins_unless_a_deployment_regex_is_configured(regex, local, expected):
    assert _preflight(regex, local) == expected
