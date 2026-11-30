"""The next test must receive fresh loop-bound clients and a released same-key request lease."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap


def test_autouse_fixture_resets_shared_redis_and_dedup_state(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[3]
    probe = tmp_path / "test_runtime_reset.py"
    probe.write_text(
        textwrap.dedent(
            """
            import asyncio
            from pathlib import Path

            def test_dirty_runtime():
                from framework.utils import redis_pool
                from framework.execution import request_lock
                from framework.batch import wake_throttle
                from framework.agents import shared_registry
                from framework.services import ServiceRegistry
                from framework.context import tool_context
                from framework.database import connection
                from framework.services.tenant_llm_service import (
                    store_tenant_litellm_credentials, ResolvedLiteLLMCredentials,
                )
                from framework.skills.defaults import load_skill_defaults
                from framework.artifacts.defaults import _DEFAULTS
                from framework.streaming import artifact_parsers
                redis_pool._redis_checked = True
                redis_pool._redis_client = object()
                assert request_lock._local_acquire('fixture-same-key', 30) is not None
                wake_throttle._interim_wake_semaphore = asyncio.Semaphore(1)
                shared_registry.set_agent_registry(object())
                ServiceRegistry._services['fixture-probe'] = object()
                connection.set_current_tenant('fixture_tenant')
                tool_context.set_tenant_context('fixture_tenant')
                store_tenant_litellm_credentials(
                    'fixture_tenant', 'openai/gpt-5.4', ResolvedLiteLLMCredentials({'api_key': 'synthetic-key'})
                )
                load_skill_defaults()
                next(iter(_DEFAULTS.values())).default_agents.append('fixture-transient')
                artifact_parsers._default_artifact_types_cache = {'fixture-transient': True}

            def test_next_request():
                from framework.utils import redis_pool
                from framework.execution import request_lock
                from framework.batch import wake_throttle
                from framework.agents import shared_registry
                from framework.services import ServiceRegistry
                from framework.context import tool_context
                from framework.database import connection
                from framework.services.tenant_llm_service import _credential_cache
                from framework.skills.defaults import _discover_skill_layers
                from framework.artifacts.defaults import _DEFAULTS
                from framework.streaming import artifact_parsers
                assert redis_pool._redis_client is None and redis_pool._redis_checked is False
                assert request_lock._local_acquire('fixture-same-key', 30) is not None
                assert wake_throttle._interim_wake_semaphore is None
                assert shared_registry._agent_registry is None
                assert ServiceRegistry._services == {}
                assert connection.get_current_tenant() is None
                assert tool_context.get_tenant_id() is None
                assert _credential_cache == {}
                assert _discover_skill_layers.cache_info().currsize == 0
                assert all('fixture-transient' not in item.default_agents for item in _DEFAULTS.values())
                assert artifact_parsers._default_artifact_types_cache is None
                Path(__file__).with_suffix('.complete').write_text('fresh-client-and-released-lease')
            """
        ),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    for key in (
        "DATABASE_URL",
        "TENANT",
        "REDIS_URL",
        "BUDGET_TEST_DATABASE_URL",
        "BUDGET_TEST_REDIS_URL",
        "PROVIDER_ACCOUNTING_TEST_REDIS_URL",
        "RUNTIME_SESSION_TEST_DATABASE_URL",
        "PYTEST_ADDOPTS",
    ):
        environment.pop(key, None)
    environment.update(PYTHON_DOTENV_DISABLED="1", LITELLM_LOCAL_MODEL_COST_MAP="True")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--noconftest",
            "-p",
            "no:cacheprovider",
            "-c",
            str(root / "pyproject.toml"),
            "-p",
            "tests.conftest",
            "-p",
            "tests.unit.conftest",
            f"{probe}::test_dirty_runtime",
            f"{probe}::test_next_request",
            "--no-cov",
            "-q",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert probe.with_suffix(".complete").read_text() == "fresh-client-and-released-lease"
