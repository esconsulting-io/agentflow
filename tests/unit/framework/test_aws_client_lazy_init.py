import asyncio
import hashlib
import threading
import time
from unittest.mock import AsyncMock

import pytest

from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.fixture(autouse=True)
def declared_platform_secret_source(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setattr(module.settings, "PLATFORM_LLM_API_KEY_SOURCE", "secrets_manager_then_environment")


@pytest.mark.parametrize(
    ("provider", "environment_name"),
    [
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("google", "GEMINI_API_KEY"),
        ("xai", "XAI_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
    ],
)
async def test_platform_provider_key_resolution_prefers_secrets_manager(
    monkeypatch,
    provider,
    environment_name,
):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setenv(environment_name, "environment-key")
    manager = AsyncMock()
    manager.get_api_key.return_value = "secret-key"

    resolved = await module.resolve_platform_provider_api_key(provider, secrets_manager=manager)

    assert resolved == "secret-key"
    manager.get_api_key.assert_awaited_once_with(provider)


@pytest.mark.parametrize(
    ("provider", "environment_name"),
    [
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("google", "GEMINI_API_KEY"),
        ("xai", "XAI_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
    ],
)
async def test_platform_provider_key_resolution_falls_back_to_environment(
    monkeypatch,
    provider,
    environment_name,
):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setenv(environment_name, "environment-key")
    manager = AsyncMock()
    manager.get_api_key.return_value = None

    resolved = await module.resolve_platform_provider_api_key(provider, secrets_manager=manager)

    assert resolved == "environment-key"
    manager.get_api_key.assert_awaited_once_with(provider)


class _FakeSecretsClient:
    def __init__(self) -> None:
        self.secret_ids: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        import json

        self.secret_ids.append(SecretId)
        return {"SecretString": json.dumps({"api_key": "sk-test"})}


def test_secrets_manager_does_not_create_boto_client_on_init(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    created_clients = []

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return object()

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    module.SecretsManagerService()

    assert created_clients == []


def test_secrets_manager_creates_client_only_when_fetching(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    created_clients = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.SecretsManagerService()

    assert service._get_client() is fake_client
    assert service._get_client() is fake_client
    assert created_clients == [("secretsmanager", {"region_name": service.region})]


@pytest.mark.parametrize(
    ("configured_prefix", "expected_secret_id"),
    [
        (None, "agentflow/prod/llm/openai"),
        ("agentflow", "agentflow/prod/llm/openai"),
        ("agentflow/", "agentflow/prod/llm/openai"),
        ("/agentflow/", "agentflow/prod/llm/openai"),
        ("", "agentflow/prod/llm/openai"),
        ("/", "agentflow/prod/llm/openai"),
    ],
)
def test_secrets_manager_normalizes_secret_prefix(monkeypatch, configured_prefix, expected_secret_id):
    from agentflow_core.llm.providers import secrets_manager as module

    if configured_prefix is None:
        monkeypatch.delenv("AGENTFLOW_SECRET_PREFIX", raising=False)
    else:
        monkeypatch.setenv("AGENTFLOW_SECRET_PREFIX", configured_prefix)

    monkeypatch.setattr(module, "settings", type(module.settings)(_env_file=None))
    fake_client = _FakeSecretsClient()
    service = module.SecretsManagerService()
    service.environment = "prod"
    service.client = fake_client

    assert service._fetch_secret("openai") == "sk-test"
    assert fake_client.secret_ids == [expected_secret_id]


async def test_platform_key_rotation_respects_configured_expiry(monkeypatch):
    from types import SimpleNamespace

    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setenv("SECRETS_CACHE_TTL_SEC", "10")
    monkeypatch.setattr(module, "settings", type(module.settings)(_env_file=None))
    now = 100
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    keys = iter(["first", "rotated"])
    service = module.SecretsManagerService()
    monkeypatch.setattr(service, "_fetch_secret", lambda _provider: next(keys))

    assert await service.get_api_key("openai") == "first"
    now += 9
    assert await service.get_api_key("openai") == "first"
    now += 1
    assert await service.get_api_key("openai") == "rotated"


def _botocore_unavailable_errors():
    from botocore.exceptions import EndpointConnectionError, NoCredentialsError

    return [
        NoCredentialsError(),
        EndpointConnectionError(endpoint_url="https://secretsmanager.us-east-1.amazonaws.com/"),
    ]


@pytest.mark.parametrize("boto_error", _botocore_unavailable_errors())
def test_secrets_manager_raises_when_aws_unavailable(boto_error):
    from agentflow_core.llm.providers import secrets_manager as module

    class _UnavailableClient:
        def get_secret_value(self, *, SecretId: str):
            raise boto_error

    service = module.SecretsManagerService()
    service.environment = "prod"
    service.client = _UnavailableClient()

    with pytest.raises(module.PlatformSecretUnavailable, match="Platform credential authority is unavailable"):
        service._fetch_secret("openai")


@pytest.mark.parametrize("secret_value", ["sk-shared", None])
async def test_secrets_manager_coalesces_concurrent_uncached_fetches(monkeypatch, secret_value):
    from agentflow_core.llm.providers import secrets_manager as module

    fetch_calls = []
    service = module.SecretsManagerService()

    def _fake_fetch_secret(provider: str):
        fetch_calls.append(provider)
        time.sleep(0.05)
        return secret_value

    monkeypatch.setattr(service, "_fetch_secret", _fake_fetch_secret)

    results = await asyncio.gather(*(service.get_api_key("openai") for _ in range(5)))

    assert results == [secret_value] * 5
    assert fetch_calls == ["openai"]


async def test_secrets_manager_ignores_inflight_result_after_cache_invalidation():
    from agentflow_core.llm.providers import secrets_manager as module

    service = module.SecretsManagerService()
    task = asyncio.create_task(asyncio.sleep(0, result="sk-stale"))
    await task
    service._inflight_fetches["openai"] = task

    service.invalidate_cache()
    await service._finish_inflight_fetch("openai", task)

    assert service._cache == {}
    assert service._negative_cache == {}


async def test_secrets_manager_inflight_cleanup_waits_for_lock():
    from agentflow_core.llm.providers import secrets_manager as module

    service = module.SecretsManagerService()
    task = asyncio.create_task(asyncio.sleep(0, result="sk-fresh"))
    await task
    service._inflight_fetches["openai"] = task

    await service._inflight_fetch_lock.acquire()
    cleanup_task = asyncio.create_task(service._finish_inflight_fetch("openai", task))
    try:
        await asyncio.sleep(0)
        assert not cleanup_task.done()
        assert service._inflight_fetches["openai"] is task
    finally:
        service._inflight_fetch_lock.release()

    await cleanup_task
    assert "openai" not in service._inflight_fetches
    assert service._cache["openai"][0] == "sk-fresh"


def test_secrets_manager_cleanup_scheduler_handles_closed_loop():
    from agentflow_core.llm.providers import secrets_manager as module

    class _ClosedLoop:
        def is_closed(self) -> bool:
            return True

        def create_task(self, _cleanup):
            raise AssertionError("closed loops must not schedule cleanup")

    service = module.SecretsManagerService()
    task = type("_Task", (), {"get_loop": lambda _self: _ClosedLoop()})()

    service._schedule_inflight_fetch_cleanup("openai", task)  # type: ignore[arg-type]


def test_secrets_manager_cleanup_scheduler_closes_unscheduled_coroutine(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    class _OpenLoop:
        def is_closed(self) -> bool:
            return False

    scheduled = []

    def _rejecting_fire_and_forget(cleanup, *, description):
        scheduled.append((cleanup, description))
        raise RuntimeError("loop is closing")

    monkeypatch.setattr(module, "fire_and_forget", _rejecting_fire_and_forget)
    service = module.SecretsManagerService()
    task = type("_Task", (), {"get_loop": lambda _self: _OpenLoop()})()

    service._schedule_inflight_fetch_cleanup("openai", task)  # type: ignore[arg-type]

    assert len(scheduled) == 1
    cleanup, _description = scheduled[0]
    assert cleanup.cr_frame is None  # closed, so no "never awaited" warning


async def test_secrets_manager_cleanup_scheduler_keeps_cleanup_task_referenced(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module
    from agentflow_core.utils import async_tasks

    service = module.SecretsManagerService()
    fetch = asyncio.get_running_loop().create_future()
    fetch.set_result("sk-fresh")
    service._inflight_fetches["openai"] = fetch  # type: ignore[assignment]

    service._schedule_inflight_fetch_cleanup("openai", fetch)  # type: ignore[arg-type]
    assert any(not task.done() for task in async_tasks._background_tasks.get())

    await async_tasks.drain_background_tasks(timeout=1)
    assert "openai" not in service._inflight_fetches
    assert service._cache["openai"][0] == "sk-fresh"


async def test_secrets_manager_cache_invalidation_does_not_cancel_waiting_request(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    service = module.SecretsManagerService()
    started = threading.Event()
    release = threading.Event()

    def _fake_fetch_secret(_provider: str):
        started.set()
        assert release.wait(timeout=1)
        return "sk-late"

    monkeypatch.setattr(service, "_fetch_secret", _fake_fetch_secret)

    task = asyncio.create_task(service.get_api_key("openai"))
    assert await asyncio.to_thread(started.wait, 1)
    service.invalidate_cache()
    release.set()

    assert await task == "sk-late"
    assert service._cache == {}
    assert service._negative_cache == {}


def test_s3_service_does_not_create_boto_client_on_init(monkeypatch):
    from agentflow_core.storage import s3_service as module

    created_clients = []

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return object()

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    module.S3Service("tenant-a")

    assert created_clients == []


@pytest.mark.parametrize("configured_prefix", [None, ""])
def test_s3_service_uses_agentflow_bucket_prefix_by_default(monkeypatch, configured_prefix):
    from agentflow_core.storage import s3_service as module

    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    if configured_prefix is None:
        reset_process_settings(monkeypatch, "BUCKET_PREFIX")
    else:
        configure_process_settings(monkeypatch, BUCKET_PREFIX=configured_prefix)

    assert module.get_tenant_s3_bucket_name("tenant-a") == "agentflow-dev-tenant-a-pipeline"


def test_s3_service_normalizes_bucket_unsafe_tenant_name_without_client_init(monkeypatch):
    from agentflow_core.storage import s3_service as module

    configure_process_settings(monkeypatch, ENVIRONMENT="dev")
    configure_process_settings(monkeypatch, BUCKET_PREFIX="agentflow")
    created_clients = []

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return object()

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)
    digest = hashlib.sha256(b"tenant_with_underscore").hexdigest()[:8]

    service = module.S3Service("tenant_with_underscore")

    assert service.bucket_name == f"agentflow-dev-tenant-with-underscore-{digest}-pipeline"
    assert created_clients == []


def test_s3_service_rejects_traversal_key_parts():
    from agentflow_core.storage import s3_service as module

    service = module.S3Service("tenant-a")

    assert service._get_s3_key("attachments", "/conversation-1", "file.txt") == "attachments/conversation-1/file.txt"
    with pytest.raises(ValueError, match="parent directory"):
        service._get_s3_key("attachments", "../secret.txt")
    with pytest.raises(ValueError, match="parent directory"):
        service._get_s3_key("attachments", "\uff0e\uff0e/secret.txt")
    with pytest.raises(ValueError, match="empty"):
        service._get_s3_key("attachments", "conversation-1//file.txt")


def test_s3_service_sanitizes_unicode_metadata():
    from agentflow_core.storage import s3_service as module

    assert module._sanitize_s3_metadata({"café": "résumé", "plain": "ok"}) == {"cafe": "resume", "plain": "ok"}


def test_s3_service_creates_client_on_first_use(monkeypatch):
    from agentflow_core.storage import s3_service as module

    # Clear any ambient AWS credentials from .env so the test exercises the
    # credential-less boto3.client(...) branch deterministically regardless
    # of the developer's environment.
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    created_clients = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")

    assert service._get_s3_client() is fake_client
    assert service._get_s3_client() is fake_client
    assert created_clients == [("s3", {"region_name": service.aws_region})]


def test_s3_service_passes_explicit_credentials_when_set(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret")

    created_clients = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")
    assert service._get_s3_client() is fake_client
    assert created_clients == [
        (
            "s3",
            {
                "aws_access_key_id": "fake-key",
                "aws_secret_access_key": "fake-secret",
                "region_name": service.aws_region,
            },
        )
    ]


def test_s3_service_omits_endpoint_url_when_unset(monkeypatch):
    from agentflow_core.storage import s3_service as module

    # Clear any ambient AWS / S3 endpoint config so this test exercises the
    # default branch deterministically regardless of the developer's .env.
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)

    created_clients: list[tuple[str, dict]] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")

    assert service.endpoint_url is None
    assert "endpoint_url" not in service._client_kwargs()
    assert service._get_s3_client() is fake_client
    assert created_clients == [("s3", {"region_name": service.aws_region})]


def test_s3_service_passes_endpoint_url_from_env(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://[::1]:4569")
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)

    captured: list[dict] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        captured.append(kwargs)
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")
    assert service.endpoint_url == "http://[::1]:4569"
    assert service._get_s3_client() is fake_client
    assert captured == [
        {
            "region_name": service.aws_region,
            "endpoint_url": "http://[::1]:4569",
            "config": module.CUSTOM_ENDPOINT_CONFIG,
        }
    ]


def test_s3_service_falls_back_to_aws_endpoint_url_s3_env(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://localhost:4569")

    captured: list[dict] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        captured.append(kwargs)
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")
    assert service.endpoint_url == "http://localhost:4569"
    assert service._get_s3_client() is fake_client
    assert captured == [
        {
            "region_name": service.aws_region,
            "endpoint_url": "http://localhost:4569",
            "config": module.CUSTOM_ENDPOINT_CONFIG,
        }
    ]


def test_s3_service_constructor_endpoint_url_overrides_env(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://should-be-overridden:4569")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://also-overridden:4569")

    captured: list[dict] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        captured.append(kwargs)
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a", endpoint_url="http://[::1]:4569")
    assert service.endpoint_url == "http://[::1]:4569"
    assert service._get_s3_client() is fake_client
    assert captured == [
        {
            "region_name": service.aws_region,
            "endpoint_url": "http://[::1]:4569",
            "config": module.CUSTOM_ENDPOINT_CONFIG,
        }
    ]


def test_s3_service_endpoint_url_combines_with_credentials(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret")
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)

    captured: list[dict] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        captured.append(kwargs)
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a", endpoint_url="http://[::1]:4569")
    assert service._get_s3_client() is fake_client
    assert captured == [
        {
            "region_name": service.aws_region,
            "endpoint_url": "http://[::1]:4569",
            "config": module.CUSTOM_ENDPOINT_CONFIG,
            "aws_access_key_id": "fake-key",
            "aws_secret_access_key": "fake-secret",
        }
    ]


def test_s3_key_pair_replaces_the_aws_credentials_for_s3(monkeypatch):
    from agentflow_core.storage import s3_service as module

    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "hosted")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "local-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "local-secret")
    captured: list[dict] = []
    monkeypatch.setattr(module, "create_aws_client", lambda _name, **kwargs: captured.append(kwargs) or object())

    module.S3Service("tenant-a", endpoint_url="http://127.0.0.1:14566")._get_s3_client()

    assert (captured[0]["aws_access_key_id"], captured[0]["aws_secret_access_key"]) == ("local-key", "local-secret")
    assert "aws_session_token" not in captured[0]


def test_download_links_for_a_custom_endpoint_use_signature_version_4(monkeypatch):
    from agentflow_core.storage import s3_service as module

    monkeypatch.setenv("S3_ACCESS_KEY_ID", "local-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "local-secret")
    service = module.S3Service("tenant-a", endpoint_url="http://127.0.0.1:14566")
    service.aws_region = "us-east-1"

    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in service.generate_presigned_url("file.txt")


def test_s3_service_empty_string_endpoint_falls_back(monkeypatch):
    from agentflow_core.storage import s3_service as module

    # Clear ambient credentials and set S3_ENDPOINT_URL to the empty string
    # (what `make s3-create-bucket TENANT=foo S3_ENDPOINT_URL=` produces).
    # The empty string should fall through to AWS_ENDPOINT_URL_S3, not be
    # passed to boto3 as endpoint_url="".
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://localhost:4569")

    captured: list[dict] = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        captured.append(kwargs)
        return fake_client

    monkeypatch.setattr(module, "create_aws_client", _fake_boto3_client)

    service = module.S3Service("tenant-a")
    assert service.endpoint_url == "http://localhost:4569"
    assert service._get_s3_client() is fake_client
    assert captured == [
        {
            "region_name": service.aws_region,
            "endpoint_url": "http://localhost:4569",
            "config": module.CUSTOM_ENDPOINT_CONFIG,
        }
    ]


async def test_platform_bedrock_role_auth_does_not_probe_secrets_manager(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setattr(module.settings, "BEDROCK_API_KEY_SECRET_ID", "")
    service = module.SecretsManagerService()
    client = _FakeSecretsClient()
    monkeypatch.setattr(service, "_get_client", lambda: client)

    assert await module.resolve_platform_provider_api_key("bedrock", secrets_manager=service) is None
    assert client.secret_ids == []


async def test_platform_bedrock_explicit_secret_uses_configured_id(monkeypatch):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setattr(module.settings, "BEDROCK_API_KEY_SECRET_ID", "installation/bedrock-api-key")
    service = module.SecretsManagerService()
    client = _FakeSecretsClient()
    monkeypatch.setattr(service, "_get_client", lambda: client)

    assert await module.resolve_platform_provider_api_key("bedrock", secrets_manager=service) == "sk-test"
    assert client.secret_ids == ["installation/bedrock-api-key"]


async def test_explicit_bedrock_secret_access_denial_remains_visible(monkeypatch, caplog):
    from botocore.exceptions import ClientError

    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setattr(module.settings, "BEDROCK_API_KEY_SECRET_ID", "installation/bedrock-api-key")
    service = module.SecretsManagerService()

    class DeniedClient:
        def get_secret_value(self, *, SecretId):
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetSecretValue")

    monkeypatch.setattr(service, "_get_client", DeniedClient)

    with pytest.raises(module.PlatformSecretUnavailable, match="Platform credential authority is unavailable"):
        await module.resolve_platform_provider_api_key("bedrock", secrets_manager=service)
    assert "Configured platform secret unavailable" in caplog.text


@pytest.mark.parametrize(
    "failure",
    ["denied", "transport", "partial_credentials", "invalid_json", "missing_key", "wrong_key_type", "binary_only"],
)
async def test_platform_secret_failure_never_selects_env_payer_or_caches_failure(monkeypatch, caplog, failure):
    from botocore.exceptions import ClientError, EndpointConnectionError, PartialCredentialsError

    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setenv("OPENAI_API_KEY", "environment-payer-key")
    monkeypatch.setattr(module.settings, "PLATFORM_LLM_API_KEY_SOURCE", "secrets_manager_then_environment")
    calls = []

    class RecoveringClient:
        def get_secret_value(self, *, SecretId):
            calls.append(SecretId)
            if len(calls) > 1:
                return {"SecretString": '{"api_key":"recovered-secret-key"}'}
            if failure == "denied":
                raise ClientError(
                    {"Error": {"Code": "AccessDeniedException", "Message": "private-secret-marker"}}, "GetSecretValue"
                )
            if failure == "transport":
                raise EndpointConnectionError(endpoint_url="https://private-secret-marker.invalid")
            if failure == "partial_credentials":
                raise PartialCredentialsError(provider="env", cred_var="private-secret-marker")
            return {
                "invalid_json": {"SecretString": "private-secret-marker"},
                "missing_key": {"SecretString": '{"private-secret-marker":"value"}'},
                "wrong_key_type": {"SecretString": '{"api_key":123}'},
                "binary_only": {"SecretBinary": b"private-secret-marker"},
            }[failure]

    service = module.SecretsManagerService()
    service.client = RecoveringClient()
    service._cache["openai"] = ("expired-secret-key", 0.0)
    with pytest.raises(module.PlatformSecretUnavailable) as error:
        await module.resolve_platform_provider_api_key("openai", secrets_manager=service)
    assert str(error.value) == "Platform credential authority is unavailable"
    assert service._cache == {} and service._negative_cache == {}
    assert "private-secret-marker" not in caplog.text
    assert await module.resolve_platform_provider_api_key("openai", secrets_manager=service) == "recovered-secret-key"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "source,expected,calls",
    [
        ("environment", "environment-payer-key", 0),
        ("secrets_manager", None, 1),
        ("secrets_manager_then_environment", "environment-payer-key", 1),
    ],
)
async def test_platform_secret_source_selection_and_true_absence_cache(monkeypatch, source, expected, calls):
    from botocore.exceptions import ClientError

    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setattr(module.settings, "PLATFORM_LLM_API_KEY_SOURCE", source)
    monkeypatch.setenv("OPENAI_API_KEY", "environment-payer-key")
    fetched = []

    class MissingClient:
        def get_secret_value(self, *, SecretId):
            fetched.append(SecretId)
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetSecretValue")

    service = module.SecretsManagerService()
    service.client = MissingClient()
    for _ in range(2):
        assert await module.resolve_platform_provider_api_key("openai", secrets_manager=service) == expected
    assert len(fetched) == calls


class _NoCredentialsClient:
    def __init__(self):
        self.calls = 0

    def get_secret_value(self, *, SecretId):
        from botocore.exceptions import NoCredentialsError

        self.calls += 1
        raise NoCredentialsError()


def _events(caplog, name):
    return [record for record in caplog.records if getattr(record, "event", None) == name]


async def test_no_aws_credentials_skips_secrets_manager_for_the_environment_key(monkeypatch, caplog):
    from agentflow_core.llm.providers import secrets_manager as module

    monkeypatch.setenv("OPENAI_API_KEY", "environment-payer-key")
    monkeypatch.setattr(module, "NO_AWS_CREDENTIALS_WARNED", threading.Event())
    service = module.SecretsManagerService()
    service.client = _NoCredentialsClient()

    assert await module.resolve_platform_provider_api_key("openai", secrets_manager=service) == "environment-payer-key"
    assert await module.resolve_platform_provider_api_key("openai", secrets_manager=service) == "environment-payer-key"

    [warning] = _events(caplog, "secrets_manager.skipped_no_aws_credentials")
    assert warning.levelname == "WARNING"
    assert _events(caplog, "secrets_manager.fetch_failed") == []
    assert service._cache == {}


@pytest.mark.parametrize(
    ("source", "environment_key"),
    [("secrets_manager_then_environment", None), ("secrets_manager", "environment-payer-key")],
)
async def test_no_aws_credentials_stays_unavailable_without_an_allowed_environment_key(
    monkeypatch, caplog, source, environment_key
):
    from agentflow_core.llm.providers import secrets_manager as module

    if environment_key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", environment_key)
    monkeypatch.setattr(module.settings, "PLATFORM_LLM_API_KEY_SOURCE", source)
    monkeypatch.setattr(module, "NO_AWS_CREDENTIALS_WARNED", threading.Event())
    service = module.SecretsManagerService()
    service.client = _NoCredentialsClient()

    with pytest.raises(module.PlatformSecretUnavailable) as error:
        await module.resolve_platform_provider_api_key("openai", secrets_manager=service)

    # Same exception type as any other outage, so the 503 platform_credential_unavailable body (a fixed message),
    # its event and its alerting do not change. The exception text tells the operator how to fix it.
    assert type(error.value) is module.PlatformSecretUnavailable
    assert str(error.value) == (
        "Platform credential authority is unavailable: no AWS credentials were found for Secrets Manager. "
        "Set PLATFORM_LLM_API_KEY_SOURCE=environment to use provider keys from the environment."
    )
    [failure] = _events(caplog, "secrets_manager.fetch_failed")
    assert failure.levelname == "ERROR"
    assert _events(caplog, "secrets_manager.skipped_no_aws_credentials") == []
