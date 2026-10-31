"""The operator command must cold-start without database configuration."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from tests.fixtures.catalog_ownership import drain_receipt

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


@pytest.mark.parametrize("failure", ["digest-mismatch", "secret-field"])
def test_operator_cli_rejects_receipts_without_database_or_secret_echo(tmp_path, monkeypatch, failure):
    from scripts import activate_catalog_ownership as operator

    document = drain_receipt("owned-test")
    if failure == "secret-field":
        document["token"] = "never-echo-this-fixture"
    raw = json.dumps(document).encode()
    digest = hashlib.sha256(raw).hexdigest()
    if failure == "digest-mismatch":
        digest = ("0" if digest[0] != "0" else "1") + digest[1:]
    receipt_path = tmp_path / "drain.json"
    receipt_path.write_bytes(raw)
    engine = Mock(side_effect=AssertionError("Rejected metadata must not open a database"))
    monkeypatch.setattr(operator, "create_async_engine", engine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "activate-catalog-ownership",
            "--tenant",
            "owned-test",
            "--drain-receipt",
            str(receipt_path),
            "--receipt-sha256",
            digest,
            "--expected-activation-revision",
            "0",
            "--apply",
            "--acknowledge-pre-owner-drain",
        ],
    )
    with pytest.raises(SystemExit) as error:
        operator.main()
    assert str(error.value) == "Catalog ownership operation rejected; no approved activation was completed."
    assert "never-echo" not in str(error.value) and str(receipt_path) not in str(error.value)
    engine.assert_not_called()


def test_operator_cli_help_cold_starts_without_database():
    env = dict(os.environ)
    for name in ("DATABASE_URL", "AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD", "AURORA_PORT"):
        env.pop(name, None)
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        AGENTFLOW_EXTENSION_MODULES="",
        LITELLM_LOCAL_MODEL_COST_MAP="true",
        DD_TRACE_ENABLED="false",
        MODEL_CATALOG_AUTO_REFRESH="false",
    )
    result = subprocess.run(
        [sys.executable, "-m", "scripts.activate_catalog_ownership", "--help"],
        cwd=Path(__file__).resolve().parents[3],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
