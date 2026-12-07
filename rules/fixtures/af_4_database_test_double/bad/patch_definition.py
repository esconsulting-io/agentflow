# path: tests/unit/test_example.py
from unittest.mock import patch

from framework.database import connection


def test_reads(monkeypatch, session):
    monkeypatch.setattr(connection, "get_async_session", session)  # expect: AF-4/database-test-double
    with patch("framework.database.connection.resolved_tenant_name", return_value="t1"):  # expect: AF-4/database-test-double
        pass
