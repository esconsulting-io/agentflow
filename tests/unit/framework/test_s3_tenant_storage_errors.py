"""Uploads against a missing tenant bucket must raise the typed 503 error.

Bucket creation is owned by tenant provisioning, so a NoSuchBucket during an
upload means the tenant was never (fully) provisioned. The raise site must
name that condition (``TenantStorageNotProvisioned``) so the API handler can
map it; every other S3 failure keeps its original identity.
"""

from botocore.exceptions import ClientError
import pytest

from framework.services import s3_service as module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "PutObject")


class _FailingUploadClient:
    def __init__(self, error: ClientError):
        self._error = error

    def upload_fileobj(self, *args, **kwargs):
        raise self._error

    def upload_file(self, *args, **kwargs):
        raise self._error


def _build_service(monkeypatch, error: ClientError) -> module.S3Service:
    monkeypatch.setattr(module.boto3, "client", lambda *_args, **_kwargs: _FailingUploadClient(error))
    return module.S3Service("acme")


async def test_upload_to_missing_bucket_raises_tenant_storage_not_provisioned(monkeypatch):
    service = _build_service(monkeypatch, _client_error("NoSuchBucket"))

    with pytest.raises(module.TenantStorageNotProvisioned) as exc_info:
        await service.upload_bytes(b"payload", "temp", "file.txt")

    assert exc_info.value.tenant == "acme"
    assert exc_info.value.bucket_name == service.bucket_name
    assert isinstance(exc_info.value.__cause__, ClientError)


async def test_file_upload_to_missing_bucket_raises_tenant_storage_not_provisioned(monkeypatch, tmp_path):
    service = _build_service(monkeypatch, _client_error("NoSuchBucket"))
    source = tmp_path / "source.txt"
    source.write_text("payload")

    with pytest.raises(module.TenantStorageNotProvisioned) as exc_info:
        await service.upload_file(str(source), "temp", "file.txt")

    assert exc_info.value.tenant == "acme"
    assert exc_info.value.bucket_name == service.bucket_name
    assert isinstance(exc_info.value.__cause__, ClientError)


async def test_upload_failure_other_than_missing_bucket_keeps_its_identity(monkeypatch):
    service = _build_service(monkeypatch, _client_error("AccessDenied"))

    with pytest.raises(ClientError):
        await service.upload_bytes(b"payload", "temp", "file.txt")
