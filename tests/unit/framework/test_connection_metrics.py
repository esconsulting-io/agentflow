"""Operator metrics must distinguish physical opens from repeated pool use."""

from collections import Counter
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

import agentflow_core.database.connection_metrics as metrics


def test_physical_metrics_distinguish_reuse_overflow_and_invalidation(monkeypatch):
    counts = Counter()
    timings = []
    observations = []

    @contextmanager
    def capture_span(_name, *, resource, tags):
        observations.append((resource, dict(tags)))
        yield

    def increment(name, *, include_tenant):
        assert include_tenant is False
        counts[name] += 1

    def histogram(name, value, *, include_tenant):
        assert include_tenant is False
        timings.append((name, value))

    monkeypatch.setattr(metrics, "safe_increment", increment)
    monkeypatch.setattr(metrics, "safe_histogram", histogram)
    monkeypatch.setattr(metrics, "start_span", capture_span)
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=1)
    pool_id = metrics.install_connection_metrics(engine, pool_settings={"retained_size": 1, "max_overflow": 1})
    try:
        for _ in range(3):
            with engine.connect() as connection:
                assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert counts == {
            "database.connection.attempt": 1,
            "database.connection.opened": 1,
            "database.pool.checkout": 3,
            "database.pool.checkin": 3,
        }

        with engine.connect(), engine.connect():
            assert counts["database.connection.opened"] == 2
        assert counts["database.connection.closed"] == 1

        with engine.connect() as connection:
            connection.invalidate()
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert counts == {
            "database.connection.attempt": 3,
            "database.connection.opened": 3,
            "database.connection.closed": 2,
            "database.connection.invalidated": 1,
            "database.pool.checkout": 7,
            "database.pool.checkin": 7,
        }
        assert Counter(name for name, _ in timings) == {
            "database.connection.open_seconds": 3,
            "database.pool.connection_hold_seconds": 7,
        }
        assert all(value >= 0 for _, value in timings)
        borrows = [tags for action, tags in observations if action == "checkout"]
        returns = [tags for action, tags in observations if action == "checkin"]
        assert [item["db.connection.id"] for item in borrows[:3]] == [borrows[0]["db.connection.id"]] * 3
        assert [item["db.connection.reused"] for item in borrows[:3]] == [False, True, True]
        assert sorted(item["db.connection.id"] for item in borrows) == sorted(
            item["db.connection.id"] for item in returns
        )
        assert borrows[-1]["db.connection.id"] != borrows[-2]["db.connection.id"]
        assert all(item["db.pool.id"] == pool_id for _, item in observations)
        assert all(item["db.pool.retained_size"] == item["db.pool.max_overflow"] == 1 for _, item in observations)
    finally:
        engine.dispose()
    assert counts["database.connection.closed"] == 3
