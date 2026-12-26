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

            _KEEP = []

            def test_dirty_runtime():
                from agentflow_core.utils import redis_pool
                from agentflow_core.execution import request_lock
                from agentflow_core.batch import wake_throttle
                from agentflow_core.agent_catalog import shared_registry
                from agentflow_core.utils.service_registry import ServiceRegistry
                from agentflow_core.context import tool_context
                from agentflow_core.database import connection
                from agentflow_core.skills.defaults import load_skill_defaults
                from agentflow_core.artifacts.defaults import _DEFAULTS
                from agentflow_core.streaming import artifact_parsers
                _dirty_loop = asyncio.new_event_loop()
                _dirty_loop.run_until_complete(redis_pool.get_shared_redis())
                _dirty_loop.run_until_complete(redis_pool.get_blocking_redis())
                _KEEP.append(_dirty_loop)
                assert len(redis_pool.shared_redis) == 1 and len(redis_pool.blocking_redis) == 1
                assert request_lock._local_acquire('fixture-same-key', 30) is not None
                shared_registry.set_agent_registry(object())
                ServiceRegistry._services['fixture-probe'] = object()
                connection.set_current_tenant('fixture_tenant')
                tool_context.set_tenant_context('fixture_tenant')
                load_skill_defaults()
                next(iter(_DEFAULTS.values())).default_agents.append('fixture-transient')
                artifact_parsers.artifact_vocabulary.defaults = {'fixture-transient': True}

            def test_next_request():
                from agentflow_core.utils import redis_pool
                from agentflow_core.execution import request_lock
                from agentflow_core.batch import wake_throttle
                from agentflow_core.agent_catalog import shared_registry
                from agentflow_core.utils.service_registry import ServiceRegistry
                from agentflow_core.context import tool_context
                from agentflow_core.database import connection
                from agentflow_core.skills.defaults import _discover_skill_layers
                from agentflow_core.artifacts.defaults import _DEFAULTS
                from agentflow_core.streaming import artifact_parsers
                assert len(redis_pool.shared_redis) == 0 and len(redis_pool.blocking_redis) == 0
                assert request_lock._local_acquire('fixture-same-key', 30) is not None
                assert shared_registry.agent_registry_slot.value is None
                assert ServiceRegistry._services == {}
                assert connection.get_current_tenant() is None
                assert tool_context.get_tenant_id() is None
                assert _discover_skill_layers.cache_info().currsize == 0
                assert all('fixture-transient' not in item.default_agents for item in _DEFAULTS.values())
                assert artifact_parsers.artifact_vocabulary.defaults is None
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
