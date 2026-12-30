from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock

import pytest

from agentflow_core.tools.sandbox import worker_pool
from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerPool


def test_checkout_replenishes_before_completion_and_never_reuses_a_claimed_worker(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_PYTHON_WORKERS", "2")
    pool = SandboxWorkerPool()
    workers = []
    started = threading.Event()
    release = threading.Event()
    log = Mock()
    monkeypatch.setattr(worker_pool, "logger", log)

    def spawn():
        worker = Mock()
        worker.ready.return_value = True
        worker.failed.return_value = False
        worker.run_python.return_value = {"status": "success"}
        workers.append(worker)
        return worker

    def block(**kwargs):
        started.set()
        assert release.wait(5)
        return {"status": "success"}

    def run(tenant):
        return pool.run_python(tenant_id=tenant, params={"code": "private"}, timeout=5, startup_timeout=5)

    monkeypatch.setattr(pool, "_spawn_python_worker", spawn)
    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            pool.prewarm()
            with pool._active_condition:
                assert pool._active_condition.wait_for(lambda: len(workers) == 1, timeout=5)
                workers[0].run_python.side_effect = block
            first = executor.submit(run, "alpha")
            assert started.wait(5)
            with pool._active_condition:
                assert pool._active_condition.wait_for(lambda: len(workers) == 2, timeout=5)
                workers[1].run_python.side_effect = block
                started.clear()
            second = executor.submit(run, "beta")
            assert started.wait(5)
            with pytest.raises(RuntimeError, match="at capacity"):
                run("gamma")
            assert len(workers) == 2
            release.set()
            first.result()
            second.result()
            with pool._active_condition:
                assert pool._active_condition.wait_for(lambda: len(workers) == 3, timeout=5)
        finally:
            release.set()
            pool.shutdown()
    for worker in workers:
        worker.discard.assert_called_once()
    workers[2].run_python.assert_not_called()
    assert len(log.info.call_args_list) == 2
    for entry in log.info.call_args_list:
        assert entry.kwargs["event"] == "sandbox.python.run"
        data = entry.kwargs["data"]
        assert data["ready"] and data["wait_ms"] >= 0 and data["run_ms"] >= 0
        assert "private" not in str(entry)


def test_run_python_rejects_missing_tenant_id() -> None:
    pool = SandboxWorkerPool()
    try:
        with pytest.raises(ValueError, match="tenant_id is required"):
            pool.run_python(tenant_id=" ", params={}, timeout=1.0, startup_timeout=1.0)
    finally:
        pool.shutdown()
