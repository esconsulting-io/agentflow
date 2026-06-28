import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeSecretsClient:
    def __init__(self) -> None:
        self.secret_ids: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        import json

        self.secret_ids.append(SecretId)
        return {"SecretString": json.dumps({"api_key": "sk-test"})}


def test_secrets_manager_does_not_create_boto_client_on_init(monkeypatch):
    from framework.services import secrets_manager as module

    created_clients = []

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return object()

    monkeypatch.setattr(module.boto3, "client", _fake_boto3_client)

    module.SecretsManagerService()

    assert created_clients == []


def test_secrets_manager_creates_client_only_when_fetching(monkeypatch):
    from framework.services import secrets_manager as module

    created_clients = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module.boto3, "client", _fake_boto3_client)

    service = module.SecretsManagerService()

    assert service._get_client() is fake_client
    assert service._get_client() is fake_client
    assert created_clients == [("secretsmanager", {"region_name": service.region})]


@pytest.mark.parametrize(
    ("configured_prefix", "expected_secret_id"),
    [
        (None, "syncly/prod/llm/openai"),
        ("agentflow", "agentflow/prod/llm/openai"),
        ("agentflow/", "agentflow/prod/llm/openai"),
        ("/agentflow/", "agentflow/prod/llm/openai"),
        ("", "syncly/prod/llm/openai"),
        ("/", "syncly/prod/llm/openai"),
    ],
)
def test_secrets_manager_normalizes_secret_prefix(monkeypatch, configured_prefix, expected_secret_id):
    from framework.services import secrets_manager as module

    if configured_prefix is None:
        monkeypatch.delenv("AGENTFLOW_SECRET_PREFIX", raising=False)
    else:
        monkeypatch.setenv("AGENTFLOW_SECRET_PREFIX", configured_prefix)

    fake_client = _FakeSecretsClient()
    service = module.SecretsManagerService()
    service.environment = "prod"
    service.client = fake_client

    assert service._fetch_secret("openai") == "sk-test"
    assert fake_client.secret_ids == [expected_secret_id]


def _botocore_unavailable_errors():
    from botocore.exceptions import EndpointConnectionError, NoCredentialsError

    return [
        NoCredentialsError(),
        EndpointConnectionError(endpoint_url="https://secretsmanager.us-east-1.amazonaws.com/"),
    ]


@pytest.mark.parametrize("boto_error", _botocore_unavailable_errors())
def test_secrets_manager_returns_none_when_aws_unavailable(boto_error):
    from framework.services import secrets_manager as module

    class _UnavailableClient:
        def get_secret_value(self, *, SecretId: str):
            raise boto_error

    service = module.SecretsManagerService()
    service.environment = "prod"
    service.client = _UnavailableClient()

    # NoCredentialsError and EndpointConnectionError are BotoCoreError subclasses
    # (a separate hierarchy from ClientError) and must degrade to None so the
    # env-key fallback runs in credential-less / network-disconnected
    # environments (local dev, CI, some deploys).
    assert service._fetch_secret("openai") is None


def test_s3_service_does_not_create_boto_client_on_init(monkeypatch):
    from framework.services import s3_service as module

    created_clients = []

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return object()

    monkeypatch.setattr(module.boto3, "client", _fake_boto3_client)

    module.S3Service("tenant-a")

    assert created_clients == []


def test_s3_service_rejects_bucket_unsafe_tenant_name():
    from framework.services import s3_service as module

    with pytest.raises(ValueError, match="cannot be used in tenant-scoped S3 bucket names"):
        module.S3Service("tenant_with_underscore")


def test_s3_service_rejects_traversal_key_parts():
    from framework.services import s3_service as module

    service = module.S3Service("tenant-a")

    assert service._get_s3_key("attachments", "/conversation-1", "file.txt") == "attachments/conversation-1/file.txt"
    with pytest.raises(ValueError, match="parent directory"):
        service._get_s3_key("attachments", "../secret.txt")
    with pytest.raises(ValueError, match="parent directory"):
        service._get_s3_key("attachments", "\uff0e\uff0e/secret.txt")
    with pytest.raises(ValueError, match="empty"):
        service._get_s3_key("attachments", "conversation-1//file.txt")


def test_s3_service_sanitizes_unicode_metadata():
    from framework.services import s3_service as module

    assert module._sanitize_s3_metadata({"café": "résumé", "plain": "ok"}) == {"cafe": "resume", "plain": "ok"}


def test_s3_service_creates_client_on_first_use(monkeypatch):
    from framework.services import s3_service as module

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

    monkeypatch.setattr(module.boto3, "client", _fake_boto3_client)

    service = module.S3Service("tenant-a")

    assert service._get_s3_client() is fake_client
    assert service._get_s3_client() is fake_client
    assert created_clients == [("s3", {"region_name": service.aws_region})]


def test_s3_service_passes_explicit_credentials_when_set(monkeypatch):
    from framework.services import s3_service as module

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret")

    created_clients = []
    fake_client = object()

    def _fake_boto3_client(service_name, **kwargs):
        created_clients.append((service_name, kwargs))
        return fake_client

    monkeypatch.setattr(module.boto3, "client", _fake_boto3_client)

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
