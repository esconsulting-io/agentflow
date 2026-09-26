"""Operator metrics must distinguish physical opens from repeated pool use."""

from collections import Counter

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

import framework.database.connection_metrics as metrics


def test_physical_metrics_distinguish_reuse_overflow_and_invalidation(monkeypatch):
    counts = Counter()
    timings = []

    def increment(name, *, include_tenant):
        assert include_tenant is False
        counts[name] += 1

    def histogram(name, value, *, include_tenant):
        assert include_tenant is False
        timings.append((name, value))

    monkeypatch.setattr(metrics, "safe_increment", increment)
    monkeypatch.setattr(metrics, "safe_histogram", histogram)
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=1)
    metrics.install_connection_metrics(engine)
    try:
        for _ in range(3):
            with engine.connect() as connection:
                assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert counts == {"database.connection.attempt": 1, "database.connection.opened": 1}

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
        }
        assert len(timings) == 3
        assert all(name == "database.connection.open_seconds" and value >= 0 for name, value in timings)
    finally:
        engine.dispose()
    assert counts["database.connection.closed"] == 3
