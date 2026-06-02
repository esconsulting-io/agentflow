import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
