from __future__ import annotations

from scripts.ci_worker_isolation import isolate_worker_redis, with_port, worker_redis_port


def test_each_worker_gets_its_own_redis_port() -> None:
    assert worker_redis_port({"CI_REDIS_WORKER_PORT_BASE": "6400", "PYTEST_XDIST_WORKER": "gw0"}) == 6400
    assert worker_redis_port({"CI_REDIS_WORKER_PORT_BASE": "6400", "PYTEST_XDIST_WORKER": "gw11"}) == 6411


def test_isolation_is_off_without_a_port_base_or_outside_a_worker() -> None:
    assert worker_redis_port({"PYTEST_XDIST_WORKER": "gw3"}) is None
    assert worker_redis_port({"CI_REDIS_WORKER_PORT_BASE": "6400"}) is None
    assert worker_redis_port({"CI_REDIS_WORKER_PORT_BASE": "6400", "PYTEST_XDIST_WORKER": "master"}) is None


def test_port_rewrite_keeps_scheme_credentials_and_database() -> None:
    assert with_port("redis://localhost:6379/1", 6402) == "redis://localhost:6402/1"
    assert with_port("redis://user:secret@127.0.0.1:6379/15", 6402) == "redis://user:secret@127.0.0.1:6402/15"


def test_isolate_worker_redis_rewrites_every_suite_redis_url() -> None:
    environment = {
        "CI_REDIS_WORKER_PORT_BASE": "6400",
        "PYTEST_XDIST_WORKER": "gw2",
        "REDIS_URL": "redis://localhost:6379/0",
        "BUDGET_TEST_REDIS_URL": "redis://localhost:6379/1",
        "PROVIDER_ACCOUNTING_TEST_REDIS_URL": "redis://localhost:6379/0",
        "UNRELATED_URL": "redis://localhost:6379/9",
    }

    isolate_worker_redis(environment)

    assert environment["REDIS_URL"] == "redis://localhost:6402/0"
    assert environment["BUDGET_TEST_REDIS_URL"] == "redis://localhost:6402/1"
    assert environment["PROVIDER_ACCOUNTING_TEST_REDIS_URL"] == "redis://localhost:6402/0"
    assert environment["UNRELATED_URL"] == "redis://localhost:6379/9"
