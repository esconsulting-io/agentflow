import os
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = [pytest.mark.integration]

_ROOT = Path(__file__).parents[2]
_TRUSTED_AUDIENCES = '{"https://issuer.example.com/": ["agentflow-api"]}'


def _import_settings(**overrides: str) -> subprocess.CompletedProcess[str]:
    environment = {name: value for name, value in os.environ.items() if name != "DEV_AUTH_BYPASS"}
    environment.update(PYTHON_DOTENV_DISABLED="1", **overrides)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from config.settings import local_development_features_enabled as enabled; print(enabled())",
        ],
        cwd=_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@pytest.mark.parametrize("environment", ["prod", "production", "prod-next", "stage", "staging", " Prod ", "StAgInG"])
def test_production_like_boot_rejects_the_local_development_flag(environment):
    result = _import_settings(
        ENVIRONMENT=environment,
        LOCAL_DEVELOPMENT="true",
        ENCRYPTION_KEY="0" * 64,
        AUTH0_USER_TRUSTED_ISSUER_AUDIENCES=_TRUSTED_AUDIENCES,
        AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES=_TRUSTED_AUDIENCES,
    )
    assert result.returncode != 0
    assert "RuntimeError: LOCAL_DEVELOPMENT=true is not allowed in production-like environments" in result.stderr


@pytest.mark.parametrize("environment", ["dev-next", "preview"])
def test_shared_non_production_environments_keep_the_local_development_flag(environment):
    result = _import_settings(ENVIRONMENT=environment, LOCAL_DEVELOPMENT="true")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "True"
