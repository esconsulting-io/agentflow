"""Platform identity reuse must not conceal refreshed credentials or STS failures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from botocore import UNSIGNED
from botocore.config import Config
import pytest

from agentflow_core.llm.providers import bedrock_identity as identity
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tenant_models.tenant_llm_service import _platform_bedrock_default_chain_components as resolve


def test_owned_aws_client_bounds_io_and_preserves_signing_and_service_options():
    with closing(
        identity.create_aws_client(
            "s3",
            region_name="us-east-1",
            endpoint_url="https://storage.example/",
            config=Config(signature_version=UNSIGNED, read_timeout=17, s3={"addressing_style": "path"}),
        )
    ) as client:
        config = client.meta.config
        assert config.connect_timeout == 10
        assert config.read_timeout == 17
        assert config.max_pool_connections == 100
        assert config.signature_version is UNSIGNED
        assert config.s3 == {"addressing_style": "path"}
        assert client.meta.endpoint_url == "https://storage.example/"


@pytest.fixture
def aws(monkeypatch):
    identity.clear_platform_identity_cache_for_testing()
    assert not identity._identity_refreshes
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
    yield clock, frozen, credentials, session, factory
    identity.clear_platform_identity_cache_for_testing()


def _join_identity_refreshes() -> None:
    for refresh in list(identity._identity_refreshes.values()):
        refresh.join(timeout=5)
    assert not identity._identity_refreshes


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
    _join_identity_refreshes()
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


_REFRESHED_CALLER = {
    "Account": "123456789012",
    "Arn": "arn:aws:sts::123456789012:assumed-role/agentflow/session",
    "UserId": "role:refreshed-session",
}


def test_stale_identity_is_served_while_one_background_sts_call_reconfirms_it(aws):
    clock, _frozen, _credentials, session, _factory = aws
    sts = session.client.return_value
    confirmed = resolve("us-west-2")
    entered, release = threading.Event(), threading.Event()

    def held_caller_identity():
        entered.set()
        assert release.wait(timeout=5)
        return _REFRESHED_CALLER

    sts.get_caller_identity.side_effect = held_caller_identity
    clock[0] = 100 + identity._TTL_SECONDS
    served = [resolve("us-west-2") for _ in range(3)]
    assert entered.wait(timeout=5)

    assert served == [confirmed] * 3
    assert sts.get_caller_identity.call_count == 2
    assert len(identity._identity_refreshes) == 1
    release.set()
    _join_identity_refreshes()
    assert resolve("us-west-2")["aws_principal_user_id"] == "role:refreshed-session"
    assert sts.get_caller_identity.call_count == 2


def test_failed_identity_refresh_is_logged_and_ends_stale_serving(aws, caplog):
    clock, _frozen, _credentials, session, _factory = aws
    sts = session.client.return_value
    confirmed = resolve("us-west-2")
    sts.get_caller_identity.side_effect = RuntimeError("STS unavailable")
    clock[0] = 100 + identity._TTL_SECONDS
    enhanced_logger = get_logger().logger
    enhanced_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=enhanced_logger.name):
            assert resolve("us-west-2") == confirmed
            _join_identity_refreshes()
    finally:
        enhanced_logger.removeHandler(caplog.handler)

    [failure] = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "bedrock.platform_identity_refresh_failed"
    ]
    assert failure.data["error_type"] == "RuntimeError"
    with pytest.raises(RuntimeError, match="Could not resolve the AWS payer identity"):
        resolve("us-west-2")
    assert sts.get_caller_identity.call_count == 3


def test_identity_past_max_age_blocks_on_sts(aws):
    clock, _frozen, _credentials, session, _factory = aws
    sts = session.client.return_value
    resolve("us-west-2")
    sts.get_caller_identity.return_value = _REFRESHED_CALLER
    clock[0] = 100 + identity._IDENTITY_STALE_MAX_AGE_SECONDS

    assert resolve("us-west-2")["aws_principal_user_id"] == "role:refreshed-session"
    assert not identity._identity_refreshes
    assert sts.get_caller_identity.call_count == 2
