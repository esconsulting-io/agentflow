"""Platform identity reuse must not conceal refreshed credentials or STS failures."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from framework.services import bedrock_identity as identity
from framework.services.tenant_llm_service import _platform_bedrock_default_chain_components as resolve


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setattr(identity, "_sessions", OrderedDict())
    monkeypatch.setattr(identity, "_identities", OrderedDict())
    clock = [100.0]
    monkeypatch.setattr(identity.time, "monotonic", lambda: clock[0])
    frozen = SimpleNamespace(access_key="key", secret_key="secret", token="token")
    credentials = MagicMock()
    credentials.get_frozen_credentials.side_effect = lambda: frozen
    session = MagicMock()
    session.get_credentials.return_value = credentials
    session.client.return_value.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:sts::123456789012:assumed-role/agentflow/session",
        "UserId": "role:session",
    }
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(identity.boto3, "Session", factory)
    return clock, frozen, credentials, session, factory


def test_identity_coalesces_cold_threads_and_returns_independent_values(aws):
    _clock, _frozen, credentials, session, factory = aws
    with ThreadPoolExecutor(max_workers=6) as executor:
        values = list(executor.map(resolve, ["us-west-2"] * 6))
    assert all(value == values[0] for value in values)
    assert factory.call_count == 1
    assert session.client.return_value.get_caller_identity.call_count == 1
    assert credentials.get_frozen_credentials.call_count == 6
    values[0]["aws_account_id"] = "mutated"
    assert resolve("us-west-2")["aws_account_id"] == "123456789012"


def test_identity_observes_rotation_region_environment_and_nonrenewing_expiry(aws, monkeypatch):
    clock, frozen, credentials, session, factory = aws
    first = resolve("us-west-2")
    for field in ("token", "secret_key", "access_key"):
        setattr(frozen, field, f"rotated-{field}")
        current = resolve("us-west-2")
        assert current != first
        first = current
    assert session.client.return_value.get_caller_identity.call_count == 4
    assert factory.call_count == 1
    resolve("us-east-1")
    assert session.client.return_value.get_caller_identity.call_count == 5
    monkeypatch.setenv("AWS_PROFILE", "changed-profile")
    resolve("us-west-2")
    assert factory.call_count == 3
    clock[0] = 129
    resolve("us-west-2")
    assert session.client.return_value.get_caller_identity.call_count == 5

    # A provider refresh can cross the expiry while the SDK session is still
    # fresh at entry. The identity decision must use the clock after refresh.
    def slow_refresh():
        clock[0] = 131
        return frozen

    credentials.get_frozen_credentials.side_effect = slow_refresh
    resolve("us-west-2")
    assert session.client.return_value.get_caller_identity.call_count == 6
    assert factory.call_count == 3
    resolve("us-west-2")
    assert factory.call_count == 4


def test_identity_failure_is_not_cached_and_retry_closes_transport(aws):
    _clock, _frozen, _credentials, session, _factory = aws
    sts = session.client.return_value
    caller = sts.get_caller_identity.return_value
    sts.get_caller_identity.side_effect = [RuntimeError("STS unavailable"), {}, caller]
    for _ in range(2):
        with pytest.raises(RuntimeError, match="Could not resolve the AWS payer identity"):
            resolve("us-west-2")
    assert resolve("us-west-2")["aws_account_id"] == "123456789012"
    assert sts.get_caller_identity.call_count == sts.close.call_count == 3
