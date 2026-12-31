from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock

import pytest

from agentflow_core.tools.sandbox import worker_pool
from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerPool


def test_serialize_startup_prioritize_callers_and_refill_only_when_idle(monkeypatch):
    monkeypatch.setenv("SANDBOX_MAX_PYTHON_WORKERS", "2")
    pool = SandboxWorkerPool()
    workers = []
    warming = threading.Event()
    initialized = threading.Event()
    started = [threading.Event(), threading.Event()]
    release = threading.Event()
    log = Mock()
    monkeypatch.setattr(worker_pool, "logger", log)

    def spawn():
        worker = Mock()
        worker.ready.return_value = True
        worker.failed.return_value = False
        index = len(workers)
        if index < 2:
            worker.run_python.side_effect = lambda **_kwargs: block(index)
        workers.append(worker)
        return worker

    def warm(**kwargs):
        warming.set()
        assert initialized.wait(5)

    def block(index):
        started[index].set()
        assert release.wait(5)
        return {"status": "success"}

    def run(tenant, startup=5):
        return pool.run_python(tenant_id=tenant, params={"code": "private"}, timeout=5, startup_timeout=startup)

    monkeypatch.setattr(pool, "_spawn_python_worker", spawn)
    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            pool.prewarm()
            with pool._active_condition:
                assert pool._active_condition.wait_for(lambda: len(workers) == 1, timeout=5)
                workers[0].ready.return_value = False
                workers[0].ensure_ready.side_effect = warm
            first = executor.submit(run, "alpha")
            assert warming.wait(5)
            with pytest.raises(worker_pool.SandboxWorkerTimeoutError, match="initialization"):
                run("beta", startup=0.05)
            assert len(workers) == 1
            initialized.set()
            assert started[0].wait(5)
            assert len(workers) == 1
            second = executor.submit(run, "beta")
            assert started[1].wait(5)
            with pytest.raises(RuntimeError, match="at capacity"):
                run("gamma")
            assert len(workers) == 2
            release.set()
            first.result()
            second.result()
            with pool._active_condition:
                assert pool._active_condition.wait_for(lambda: len(workers) == 3, timeout=5)
        finally:
            initialized.set()
            release.set()
            pool.shutdown()
    for worker in workers:
        worker.discard.assert_called_once()
    workers[2].run_python.assert_not_called()
    assert len(log.info.call_args_list) == 3
    for entry in log.info.call_args_list:
        assert entry.kwargs["event"] == "sandbox.python.run"
        data = entry.kwargs["data"]
        assert data["wait_ms"] >= 0
        if data["status"] == "success":
            assert data["run_ms"] >= 0
        assert "private" not in str(entry)


def test_run_python_rejects_missing_tenant_id() -> None:
    pool = SandboxWorkerPool()
    try:
        with pytest.raises(ValueError, match="tenant_id is required"):
            pool.run_python(tenant_id=" ", params={}, timeout=1.0, startup_timeout=1.0)
    finally:
        pool.shutdown()
