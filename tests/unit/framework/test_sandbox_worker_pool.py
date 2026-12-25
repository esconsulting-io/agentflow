from __future__ import annotations

import pytest

from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerPool


def test_shutdown_stops_background_eviction_thread() -> None:
    pool = SandboxWorkerPool()
    assert pool._eviction_thread.is_alive()

    pool.shutdown()

    assert pool._stop_eviction.is_set()
    pool._eviction_thread.join(timeout=2.0)
    assert not pool._eviction_thread.is_alive()


def test_run_python_rejects_missing_tenant_id() -> None:
    pool = SandboxWorkerPool()
    try:
        with pytest.raises(ValueError, match="tenant_id is required"):
            pool.run_python(tenant_id=" ", params={}, timeout=1.0, startup_timeout=1.0)
    finally:
        pool.shutdown()
