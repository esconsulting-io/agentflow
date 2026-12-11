"""
S3 service for tenant-scoped file uploads, downloads, and operations.

Each tenant gets their own S3 bucket:
  {BUCKET_PREFIX}-{ENVIRONMENT}-{tenant}-pipeline

API verified: boto3 v1.x
"""

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import mimetypes
import os
from pathlib import Path, PurePosixPath
import tempfile
import threading
from typing import Any, Literal, TypedDict, TypeVar, overload
import unicodedata
from urllib.parse import urlparse
from uuid import UUID

from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError

from config import environment as envvars
from config.settings import settings
from framework.database.connection import validate_tenant_name
from framework.knowledge.sources.slide_asset_keys import slide_asset_original_key
from framework.llm.providers.bedrock_identity import create_aws_client
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.executors import get_s3_executor, run_in_executor_with_context
from framework.utils.local_ttl_cache import MISSING
from framework.utils.lru_cache import LruCache
from framework.utils.timeout_utils import DEFAULT_TIMEOUTS, run_with_timeout

logger = get_logger()
_S3_BUCKET_SAFE_TENANT_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
_S3_BUCKET_MAX_LENGTH = 63
_S3_BUCKET_HASH_LENGTH = 8
_S3_OBJECT_MISSING_ERROR_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
_S3_BUCKET_MISSING_ERROR_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_S3_DELETE_BATCH_SIZE = 1000
_TENANT_BUCKET_DELETE_TIMEOUT_SECONDS = 600
_DEFAULT_BUCKET_PREFIX = "agentflow"
_LOCAL_S3_COMPATIBILITY_ENVIRONMENTS = {"dev", "development", "local", "test", "testing"}
_LOOPBACK_S3_COMPATIBILITY_HOSTS = {"127.0.0.1", "::1", "localhost"}
_UNSUPPORTED_S3_HARDENING_ERROR_CODES = {"MalformedXML", "NotImplemented", "XNotImplemented"}


class S3ObjectSummary(TypedDict):
    """One listed object: its key, byte size, ISO last-modified time and unquoted ETag."""

    key: str
    size: int
    last_modified: str
    etag: str


class S3ObjectMetadata(S3ObjectSummary):
    """HeadObject facts for one object, including its user metadata."""

    content_type: str
    metadata: dict[str, str]


T = TypeVar("T")


async def _in_s3_pool(func: Callable[..., T], *args: Any) -> T:
    """Run a blocking S3 SDK call on the dedicated S3 pool (never the shared default executor)."""
    return await run_in_executor_with_context(get_s3_executor(), func, *args)


class S3PurgeIncomplete(RuntimeError):
    """The SDK call finished but retained object revisions or multipart data remain."""


class TenantStorageNotProvisioned(RuntimeError):
    """Raised when a tenant-scoped S3 write hits a bucket that does not exist.

    Bucket creation is owned by tenant provisioning
    (``TenantProvisioner.provision_s3_bucket``), never by request paths. A
    missing bucket therefore means the tenant was not (fully) provisioned;
    surfacing that as a generic 500 hid the root cause during live testing.
    The FastAPI handler in ``app/asgi.py`` maps this to an actionable 503.
    """

    def __init__(self, tenant: str, bucket_name: str) -> None:
        self.tenant = tenant
        self.bucket_name = bucket_name
        super().__init__(
            f"Tenant '{tenant}' storage bucket '{bucket_name}' does not exist. "
            "Run tenant provisioning to create it before using file-backed features."
        )


class TenantStorageUnavailable(RuntimeError):
    """Raised when tenant storage safety cannot be verified right now."""

    def __init__(self, tenant: str, bucket_name: str, detail: str, *, retryable: bool) -> None:
        self.tenant = tenant
        self.bucket_name = bucket_name
        self.retryable = retryable
        super().__init__(f"Tenant '{tenant}' storage bucket '{bucket_name}' {detail}")


@dataclass(frozen=True)
class PendingS3FileUpload:
    """A file upload whose executor remains observable after a deadline."""

    s3_key: str
    local_file_path: str
    completion: asyncio.Task[None]


def is_s3_object_missing_error(error: Exception) -> bool:
    """Return whether an S3 operation failed because its exact object key is absent."""
    if not isinstance(error, ClientError):
        return False
    error_code = str(error.response.get("Error", {}).get("Code", ""))
    return error_code in _S3_OBJECT_MISSING_ERROR_CODES


def _s3_bucket_tenant_segment(tenant: str, *, reserved_length: int) -> str:
    tenant = validate_tenant_name(tenant)
    segment = "".join(char if char in _S3_BUCKET_SAFE_TENANT_CHARS else "-" for char in tenant)
    digest = hashlib.sha256(tenant.encode("utf-8")).hexdigest()[:_S3_BUCKET_HASH_LENGTH]

    if segment != tenant:
        segment = f"{segment}-{digest}"

    max_segment_length = _S3_BUCKET_MAX_LENGTH - reserved_length
    if max_segment_length < 1:
        raise ValueError("S3 bucket prefix and environment leave no room for a tenant segment")

    if len(segment) > max_segment_length:
        prefix_length = max_segment_length - _S3_BUCKET_HASH_LENGTH - 1
        if prefix_length < 1:
            raise ValueError("S3 bucket prefix and environment leave no room for a stable tenant segment")
        segment = f"{segment[:prefix_length].rstrip('-')}-{digest}"

    return segment


def get_tenant_s3_bucket_name(
    tenant: str,
    *,
    environment: str | None = None,
    bucket_prefix: str | None = None,
) -> str:
    """Return the tenant-scoped S3 bucket name used by AgentFlow storage paths."""
    tenant = validate_tenant_name(tenant)
    effective_environment = environment if environment is not None else settings.ENVIRONMENT
    effective_bucket_prefix = bucket_prefix if bucket_prefix is not None else settings.BUCKET_PREFIX
    effective_bucket_prefix = effective_bucket_prefix or _DEFAULT_BUCKET_PREFIX
    reserved_length = len(effective_bucket_prefix) + len(effective_environment) + len("pipeline") + 3
    bucket_tenant = _s3_bucket_tenant_segment(tenant, reserved_length=reserved_length)
    return f"{effective_bucket_prefix}-{effective_environment}-{bucket_tenant}-pipeline"


def _sanitize_s3_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    return {_to_ascii(str(key)): _to_ascii(str(value)) for key, value in metadata.items()}


def _normalize_s3_key_part(part: str) -> str:
    value = unicodedata.normalize("NFKC", str(part)).strip("/")
    if not value:
        return ""
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError("S3 key path parts cannot contain empty, current, or parent directory segments")
    return "/".join(segments)


def build_s3_key(file_type: str, *path_parts: str) -> str:
    """Build the canonical object key used by S3 uploads."""
    if file_type not in ["attachments", "knowledge_bases", "query_results", "temp", "toolkits"]:
        raise ValueError(f"Invalid file_type '{file_type}'")
    return "/".join(part for part in (_normalize_s3_key_part(part) for part in (file_type, *path_parts)) if part)


def _to_ascii(value: str) -> str:
    try:
        value.encode("ascii")
        return value
    except UnicodeEncodeError:
        return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")


class S3Service:
    """S3 service for tenant-scoped file operations."""

    def __init__(self, tenant: str, *, endpoint_url: str | None = None):
        """Initialize S3 service for a specific tenant.

        Args:
            tenant: Tenant name (used in bucket name construction)
            endpoint_url: Optional override for the S3 endpoint URL. When set,
                boto3 talks to this URL instead of AWS (useful for S3rver,
                LocalStack, MinIO). Resolution order:
                  1. this kwarg (if non-empty)
                  2. ``S3_ENDPOINT_URL`` env var
                  3. ``AWS_ENDPOINT_URL_S3`` env var (the AWS SDK standard)
                  4. unset (default AWS S3)

        Note: Bucket access is validated by the operation being performed.
        Construction does not resolve credentials or call AWS.

        Note: ``get_s3_service(tenant)`` caches one ``S3Service`` instance per
        tenant for the lifetime of the process; constructing
        ``S3Service(tenant, endpoint_url=...)`` after a cached instance exists
        for that tenant will return the cached one. Set the endpoint via env
        vars before the first request, or pass ``endpoint_url`` consistently.
        """
        tenant = validate_tenant_name(tenant)
        self.tenant = tenant
        self.aws_access_key_id = envvars.AWS_ACCESS_KEY_ID.get()
        self.aws_secret_access_key = envvars.AWS_SECRET_ACCESS_KEY.get()
        self.aws_session_token = envvars.AWS_SESSION_TOKEN.get()
        self.aws_region = envvars.AWS_REGION.get("us-east-1")

        resolved_endpoint = endpoint_url or envvars.S3_ENDPOINT_URL.get() or envvars.AWS_ENDPOINT_URL_S3.get() or None
        self.endpoint_url = resolved_endpoint if resolved_endpoint else None

        self.bucket_name = get_tenant_s3_bucket_name(tenant)

        self.s3_client = None
        self._s3_client_lock = threading.Lock()

        log_parts = [f"bucket={self.bucket_name}"]
        if self.endpoint_url:
            log_parts.append(f"endpoint_url={self.endpoint_url}")
        logger.info(f"S3Service initialized for tenant '{tenant}': " + ", ".join(log_parts))

    def _client_kwargs(self) -> dict[str, Any]:
        """Build the kwargs for ``create_aws_client('s3', ...)`` based on configured settings."""
        kwargs: dict[str, Any] = {"region_name": self.aws_region}
        if self.endpoint_url:
            kwargs["endpoint_url"] = self.endpoint_url
        if self.aws_access_key_id and self.aws_secret_access_key:
            kwargs["aws_access_key_id"] = self.aws_access_key_id
            kwargs["aws_secret_access_key"] = self.aws_secret_access_key
            if self.aws_session_token:
                kwargs["aws_session_token"] = self.aws_session_token
        return kwargs

    def _get_s3_client(self):
        """Lazily initialize S3 client to avoid boto3 credential resolution during service construction."""
        if self.s3_client is None:
            with self._s3_client_lock:
                if self.s3_client is None:
                    self.s3_client = create_aws_client("s3", **self._client_kwargs())
        return self.s3_client

    async def ensure_bucket_provisioned(self) -> bool:
        """Create and harden the tenant bucket if it does not already exist.

        Returns True when this call created the bucket, and False when the
        bucket already existed.
        """

        def provision_sync() -> bool:
            client = self._get_s3_client()
            created = False

            def is_local_unsupported(error: ClientError) -> bool:
                error_code = str(error.response.get("Error", {}).get("Code", ""))
                environment = settings.ENVIRONMENT.strip().lower()
                allow_unhardened = settings.S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT
                endpoint_host = urlparse(self.endpoint_url or "").hostname
                configured_hosts = {
                    host.strip().lower()
                    for host in settings.S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS.split(",")
                    if host.strip()
                }
                allowed_hosts = _LOOPBACK_S3_COMPATIBILITY_HOSTS | configured_hosts
                return bool(
                    self.endpoint_url
                    and allow_unhardened
                    and environment in _LOCAL_S3_COMPATIBILITY_ENVIRONMENTS
                    and endpoint_host in allowed_hosts
                    and error_code in _UNSUPPORTED_S3_HARDENING_ERROR_CODES
                )

            def apply_hardening(operation: str, callback: Callable[[], Any]) -> None:
                try:
                    callback()
                except ClientError as error:
                    error_code = str(error.response.get("Error", {}).get("Code", ""))
                    if is_local_unsupported(error):
                        logger.warning(
                            "Local S3 endpoint does not support bucket hardening operation",
                            event="s3.local_endpoint.hardening_unsupported",
                            data={"operation": operation, "bucket": self.bucket_name, "error_code": error_code},
                        )
                        return
                    raise

            def inspect_hardening(
                operation: str,
                callback: Callable[[], Any],
                *,
                missing_error_codes: set[str],
            ) -> Any | None:
                try:
                    return callback()
                except ClientError as error:
                    error_code = str(error.response.get("Error", {}).get("Code", ""))
                    if error_code in missing_error_codes:
                        return None
                    if is_local_unsupported(error):
                        logger.warning(
                            "Local S3 endpoint does not support inspecting bucket hardening",
                            event="s3.local_endpoint.hardening_inspect_unsupported",
                            data={"operation": operation, "bucket": self.bucket_name, "error_code": error_code},
                        )
                        return False
                    raise

            try:
                client.head_bucket(Bucket=self.bucket_name)
            except ClientError as e:
                error_code = e.response["Error"]["Code"]
                if error_code in ("404", "NoSuchBucket", "NotFound"):
                    create_kwargs: dict[str, Any] = {"Bucket": self.bucket_name}
                    if self.aws_region != "us-east-1":
                        create_kwargs["CreateBucketConfiguration"] = {
                            "LocationConstraint": self.aws_region,
                        }
                    try:
                        client.create_bucket(**create_kwargs)
                        created = True
                    except ClientError as create_error:
                        create_error_code = create_error.response["Error"]["Code"]
                        if create_error_code == "BucketAlreadyOwnedByYou":
                            created = False
                        else:
                            raise
                elif error_code in ("403", "AccessDenied"):
                    raise PermissionError(
                        f"Access denied to S3 bucket '{self.bucket_name}'. Check AWS credentials and bucket ownership."
                    ) from e
                else:
                    raise

            encryption_configuration: Any | None = None
            if not created:
                encryption_configuration = inspect_hardening(
                    "bucket encryption",
                    lambda: client.get_bucket_encryption(Bucket=self.bucket_name),
                    missing_error_codes={"ServerSideEncryptionConfigurationNotFoundError", "NoSuchBucketEncryption"},
                )

            # Existing encryption is authoritative. In particular, never
            # replace a tenant's SSE-KMS key with the AES256 default.
            should_write_encryption = created or encryption_configuration is None

            apply_hardening(
                "public-access blocking",
                lambda: client.put_public_access_block(
                    Bucket=self.bucket_name,
                    PublicAccessBlockConfiguration={
                        "BlockPublicAcls": True,
                        "IgnorePublicAcls": True,
                        "BlockPublicPolicy": True,
                        "RestrictPublicBuckets": True,
                    },
                ),
            )
            if should_write_encryption:
                apply_hardening(
                    "bucket encryption",
                    lambda: client.put_bucket_encryption(
                        Bucket=self.bucket_name,
                        ServerSideEncryptionConfiguration={
                            "Rules": [
                                {
                                    "ApplyServerSideEncryptionByDefault": {
                                        "SSEAlgorithm": "AES256",
                                    },
                                },
                            ],
                        },
                    ),
                )
            return created

        created = await run_with_timeout(provision_sync, wrap_errors=False, _executor=get_s3_executor())
        logger.info(f"Provisioned S3 bucket for tenant '{self.tenant}': bucket={self.bucket_name}, created={created}")
        return created

    async def delete_bucket_and_all_objects(self) -> bool:
        """Permanently delete the tenant bucket and every object revision.

        Versioned buckets require both object versions and delete markers to be
        removed before ``DeleteBucket`` succeeds. A second unversioned listing
        catches current/null-version objects for unversioned or suspended
        buckets and S3-compatible providers.

        Returns ``True`` when this call deleted the bucket and ``False`` when
        the bucket was already absent. Any partial-delete or access failure is
        raised so callers do not continue with destructive downstream cleanup.
        Retrying is safe: previously deleted versions simply no longer appear.
        """

        def delete_batch(client, objects: list[dict[str, str]]) -> None:
            for start in range(0, len(objects), _S3_DELETE_BATCH_SIZE):
                batch = objects[start : start + _S3_DELETE_BATCH_SIZE]
                response = client.delete_objects(
                    Bucket=self.bucket_name,
                    Delete={"Objects": batch, "Quiet": True},
                )
                errors = response.get("Errors") or []
                if errors:
                    raise RuntimeError(
                        f"Failed to delete {len(errors)} object revisions from tenant S3 bucket '{self.bucket_name}'."
                    )

        def delete_sync() -> bool:
            client = self._get_s3_client()
            try:
                client.head_bucket(Bucket=self.bucket_name)
            except ClientError as error:
                error_code = str(error.response.get("Error", {}).get("Code", ""))
                if error_code in _S3_BUCKET_MISSING_ERROR_CODES:
                    return False
                if error_code in {"403", "AccessDenied"}:
                    raise PermissionError(
                        f"Access denied to S3 bucket '{self.bucket_name}'. Check AWS credentials and bucket ownership."
                    ) from error
                raise

            try:
                version_paginator = client.get_paginator("list_object_versions")
                for page in version_paginator.paginate(Bucket=self.bucket_name):
                    versioned_objects = [
                        {"Key": item["Key"], "VersionId": item["VersionId"]}
                        for item in [*(page.get("Versions") or []), *(page.get("DeleteMarkers") or [])]
                    ]
                    delete_batch(client, versioned_objects)

                object_paginator = client.get_paginator("list_objects_v2")
                for page in object_paginator.paginate(Bucket=self.bucket_name):
                    current_objects = [{"Key": item["Key"]} for item in page.get("Contents") or []]
                    delete_batch(client, current_objects)

                client.delete_bucket(Bucket=self.bucket_name)
            except ClientError as error:
                error_code = str(error.response.get("Error", {}).get("Code", ""))
                if error_code in _S3_BUCKET_MISSING_ERROR_CODES:
                    return False
                raise
            return True

        deleted = await run_with_timeout(
            delete_sync,
            timeout=_TENANT_BUCKET_DELETE_TIMEOUT_SECONDS,
            wrap_errors=False,
            _executor=get_s3_executor(),
        )
        logger.info(f"Deleted S3 bucket for tenant '{self.tenant}': bucket={self.bucket_name}, deleted={deleted}")
        return deleted

    def _get_s3_key(self, file_type: str, *path_parts: str) -> str:
        """Generate standardized S3 key."""
        return build_s3_key(file_type, *path_parts)

    async def upload_bytes(
        self,
        content: bytes,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str = "application/octet-stream",
        expected_kb_created_at: datetime | None = None,
    ) -> str:
        """Upload bytes to S3. Returns S3 key."""
        s3_key = self._get_s3_key(file_type, *path_parts)

        upload_metadata = {
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "file_type": file_type,
            **(metadata or {}),
        }

        sanitized_metadata = _sanitize_s3_metadata(upload_metadata)

        def upload_sync():
            self._get_s3_client().upload_fileobj(
                io.BytesIO(content),
                self.bucket_name,
                s3_key,
                ExtraArgs={"ContentType": content_type, "Metadata": sanitized_metadata},
            )

        await self._run_upload(upload_sync, s3_key=s3_key, expected_created_at=expected_kb_created_at)
        logger.info(f"Uploaded bytes to S3: {s3_key} ({len(content):,} bytes)")
        return s3_key

    async def _run_upload(
        self, upload_sync: Callable[[], None], *, s3_key: str, expected_created_at: datetime | None = None
    ) -> None:
        """Track KB writes durably without holding a database lease during SDK I/O."""
        from framework.knowledge.kb_storage_writes import (  # noqa: PLC0415  # LAYER-1: cycle, framework.knowledge.kb_storage_writes imports this module at load time
            begin_kb_storage_write,
        )

        ticket = await begin_kb_storage_write(self.tenant, s3_key, expected_created_at=expected_created_at)
        completion = asyncio.create_task(_in_s3_pool(upload_sync))
        try:
            await asyncio.wait_for(asyncio.shield(completion), timeout=DEFAULT_TIMEOUTS["general"])
        except (TimeoutError, asyncio.CancelledError):
            await self._settle_storage_write(completion)
            raise
        except ClientError as error:
            error_code = str(error.response.get("Error", {}).get("Code", ""))
            if error_code in _S3_BUCKET_MISSING_ERROR_CODES:
                raise TenantStorageNotProvisioned(self.tenant, self.bucket_name) from error
            raise
        finally:
            await await_cancellation_safe(self._finish_kb_write(ticket, completion))

    async def _finish_kb_write(self, ticket, completion: asyncio.Task[None]) -> None:
        if ticket is None:
            return

        from framework.knowledge.kb_storage_writes import (  # noqa: PLC0415  # LAYER-1: cycle, framework.knowledge.kb_storage_writes imports this module at load time
            settle_kb_storage_write,
        )

        error = asyncio.CancelledError() if completion.cancelled() else completion.exception()
        known = error is None or isinstance(error, (ClientError, NoCredentialsError, PartialCredentialsError))
        await settle_kb_storage_write(ticket, error_type=None if known else type(error).__name__)

    async def upload_bytes_if_absent(
        self, content: bytes, s3_key: str, *, content_type: str, expected_kb_created_at: datetime | None = None
    ) -> bool:
        """Create an immutable object; a concurrent winner is never overwritten."""
        created = True

        def upload_sync() -> None:
            nonlocal created
            try:
                self._get_s3_client().put_object(
                    Bucket=self.bucket_name, Key=s3_key, Body=content, ContentType=content_type, IfNoneMatch="*"
                )
            except ClientError as error:
                if error.response["Error"]["Code"] != "PreconditionFailed":
                    raise
                created = False

        await self._run_upload(upload_sync, s3_key=s3_key, expected_created_at=expected_kb_created_at)
        return created

    async def download_bytes(self, s3_key: str, *, max_bytes: int) -> bytes:
        """Read a bounded object and close its stream on every outcome."""
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")

        def read_sync() -> bytes:
            response = self._get_s3_client().get_object(Bucket=self.bucket_name, Key=s3_key)
            body = response["Body"]
            try:
                if response["ContentLength"] > max_bytes:
                    raise ValueError("Stored object exceeds its byte limit")
                content = body.read(max_bytes + 1)
                if len(content) > max_bytes or len(content) != response["ContentLength"]:
                    raise ValueError("Stored object has an invalid size")
                return content
            finally:
                body.close()

        return await run_with_timeout(read_sync, wrap_errors=False, _executor=get_s3_executor())

    async def upload_file(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> str:
        """Upload a file to S3. Returns S3 key."""
        pending = self.start_file_upload(
            local_file_path,
            file_type,
            *path_parts,
            metadata=metadata,
            content_type=content_type,
        )
        try:
            return await self.await_file_upload(pending)
        except (TimeoutError, asyncio.CancelledError):
            self._observe_abandoned_file_upload(pending)
            raise

    def _observe_abandoned_file_upload(self, pending: PendingS3FileUpload) -> None:
        """Retrieve and safely log a late executor failure after its caller leaves."""

        def observe(completion: asyncio.Task[None]) -> None:
            if completion.cancelled():
                return
            error = completion.exception()
            if error is not None:
                logger.warning(
                    "S3 file upload failed after caller stopped waiting: "
                    f"tenant={self.tenant}, key={pending.s3_key}, error_type={type(error).__name__}",
                    event="s3.upload.failed_after_detach",
                )

        pending.completion.add_done_callback(observe)

    def start_file_upload(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
        expected_kb_created_at: datetime | None = None,
    ) -> PendingS3FileUpload:
        """Start an upload while retaining its real executor completion task."""
        s3_key = self._get_s3_key(file_type, *path_parts)
        local_path = Path(local_file_path)
        # Service callers pass paths created by AgentFlow upload/temp helpers;
        # this API does not accept request paths directly.
        # codeql[py/path-injection]
        if not local_path.exists():
            raise FileNotFoundError(f"Local file not found: {local_file_path}")

        if content_type is None:
            content_type = mimetypes.guess_type(local_file_path)[0] or "application/octet-stream"

        upload_metadata = {
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "original_path": local_file_path,
            "file_type": file_type,
            **(metadata or {}),
        }

        sanitized_metadata = _sanitize_s3_metadata(upload_metadata)

        def upload_sync():
            # The internal-path boundary is documented and enforced by callers above.
            # codeql[py/path-injection]
            with open(local_file_path, "rb") as file_obj:
                self._get_s3_client().upload_fileobj(
                    file_obj,
                    self.bucket_name,
                    s3_key,
                    ExtraArgs={"ContentType": content_type, "Metadata": sanitized_metadata},
                )

        async def owned_upload() -> None:
            from framework.knowledge.kb_storage_writes import (  # noqa: PLC0415  # LAYER-1: cycle, framework.knowledge.kb_storage_writes imports this module at load time
                begin_kb_storage_write,
            )

            ticket = await begin_kb_storage_write(self.tenant, s3_key, expected_created_at=expected_kb_created_at)
            transfer = asyncio.create_task(_in_s3_pool(upload_sync))
            try:

                async def wait_transfer() -> None:
                    await transfer

                await await_cancellation_safe(wait_transfer())
            finally:
                await await_cancellation_safe(self._finish_kb_write(ticket, transfer))

        completion = asyncio.create_task(owned_upload())
        return PendingS3FileUpload(
            s3_key=s3_key,
            local_file_path=local_file_path,
            completion=completion,
        )

    async def await_file_upload(
        self,
        pending: PendingS3FileUpload,
    ) -> str:
        """Wait for an upload deadline without cancelling executor work.

        The general storage deadline always applies. A caller that needs a shorter
        deadline wraps the call in ``asyncio.timeout``; the shield keeps the executor
        work running either way.
        """
        try:
            await asyncio.wait_for(asyncio.shield(pending.completion), timeout=DEFAULT_TIMEOUTS["general"])
        except ClientError as error:
            error_code = str(error.response.get("Error", {}).get("Code", ""))
            if error_code in _S3_BUCKET_MISSING_ERROR_CODES:
                raise TenantStorageNotProvisioned(self.tenant, self.bucket_name) from error
            raise
        # codeql[py/path-injection]
        size = await _in_s3_pool(os.path.getsize, pending.local_file_path)
        logger.info(f"Uploaded to S3: {pending.s3_key} ({size:,} bytes)")
        return pending.s3_key

    @overload
    async def download_file(
        self, s3_key: str, local_file_path: str | None = ..., *, return_content: Literal[True]
    ) -> bytes: ...
    @overload
    async def download_file(
        self, s3_key: str, local_file_path: str | None = ..., *, return_content: Literal[False] = False
    ) -> str: ...
    async def download_file(
        self, s3_key: str, local_file_path: str | None = None, return_content: bool = False
    ) -> str | bytes:
        """Download a file from S3.

        Returns bytes when ``return_content`` is true; otherwise returns the
        requested local path. When no local path is supplied, the caller owns
        the generated temporary file and must remove it after consuming it.
        """
        if return_content:

            def get_object_sync():
                return self._get_s3_client().get_object(Bucket=self.bucket_name, Key=s3_key)["Body"].read()

            return await run_with_timeout(get_object_sync, wrap_errors=False, _executor=get_s3_executor())

        owns_temp_file = False
        if local_file_path is None:
            fd, local_file_path = tempfile.mkstemp(
                prefix="agentflow_s3_",
                suffix=Path(PurePosixPath(s3_key).name).suffix,
            )
            os.close(fd)
            owns_temp_file = True

        Path(local_file_path).parent.mkdir(parents=True, exist_ok=True)

        def download_sync():
            return self._get_s3_client().download_file(self.bucket_name, s3_key, local_file_path)

        completion = asyncio.create_task(_in_s3_pool(download_sync))
        try:
            try:
                await asyncio.wait_for(asyncio.shield(completion), timeout=DEFAULT_TIMEOUTS["general"])
            except (TimeoutError, asyncio.CancelledError):
                await self._settle_storage_write(completion)
                raise
        except BaseException:
            if owns_temp_file:
                try:
                    os.remove(local_file_path)
                except OSError:
                    logger.warning(
                        "Failed to clean up temporary S3 download",
                        exc_info=True,
                        event="s3.download.temp_cleanup_failed",
                    )
            raise
        logger.info(f"Downloaded from S3: {s3_key}")
        return local_file_path

    async def delete_file(self, s3_key: str) -> bool:
        """Delete a file from S3. Returns True if deleted, False if not found."""
        try:

            def delete_sync():
                return self._get_s3_client().delete_object(Bucket=self.bucket_name, Key=s3_key)

            await run_with_timeout(delete_sync, wrap_errors=False, _executor=get_s3_executor())
            logger.info(f"Deleted from S3: {s3_key}")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                return False
            raise

    async def list_files(self, prefix: str = "", max_keys: int | None = None) -> list[S3ObjectSummary]:
        """List files in S3 with optional prefix filter.

        When ``max_keys`` is ``None`` (default), all matching objects are returned by
        walking ``list_objects_v2`` pagination via boto3's paginator. Pass an explicit
        ``max_keys`` to cap the result; the cap is enforced across pages.
        """

        def list_sync():
            paginator = self._get_s3_client().get_paginator("list_objects_v2")
            paginate_kwargs: dict[str, Any] = {"Bucket": self.bucket_name, "Prefix": prefix}
            if max_keys is not None:
                # PaginationConfig.MaxItems caps the total across all pages so callers
                # that pass a small max_keys never page beyond what they asked for.
                paginate_kwargs["PaginationConfig"] = {"MaxItems": max_keys}
            collected: list[dict[str, Any]] = []
            for page in paginator.paginate(**paginate_kwargs):
                collected.extend(page.get("Contents", []) or [])
            return collected

        objects = await run_with_timeout(list_sync, wrap_errors=False, _executor=get_s3_executor())
        return [
            {
                "key": obj["Key"],
                "size": obj["Size"],
                "last_modified": obj["LastModified"].isoformat(),
                "etag": obj["ETag"].strip('"'),
            }
            for obj in objects
        ]

    async def file_exists(self, s3_key: str) -> bool:
        """Check if a file exists in S3."""
        try:

            def head_sync():
                return self._get_s3_client().head_object(Bucket=self.bucket_name, Key=s3_key)

            await run_with_timeout(head_sync, wrap_errors=False, _executor=get_s3_executor())
            return True
        except ClientError as e:
            if is_s3_object_missing_error(e):
                return False
            raise

    def generate_presigned_url(self, s3_key: str, expiration: int = 3600, http_method: str = "GET") -> str:
        """Generate presigned URL for S3 file access."""
        return self._get_s3_client().generate_presigned_url(
            "get_object" if http_method == "GET" else "put_object",
            Params={"Bucket": self.bucket_name, "Key": s3_key},
            ExpiresIn=expiration,
        )

    async def get_file_metadata(self, s3_key: str) -> S3ObjectMetadata:
        """Get metadata for a file in S3."""

        def head_sync():
            return self._get_s3_client().head_object(Bucket=self.bucket_name, Key=s3_key)

        response = await run_with_timeout(head_sync, wrap_errors=False, _executor=get_s3_executor())
        return {
            "key": s3_key,
            "size": response["ContentLength"],
            "last_modified": response["LastModified"].isoformat(),
            "content_type": response.get("ContentType", "application/octet-stream"),
            "etag": response["ETag"].strip('"'),
            "metadata": response.get("Metadata", {}),
        }

    async def upload_kb_file(
        self,
        kb_id: str,
        local_file_path: str,
        *,
        original_filename: str | None = None,
        expected_kb_created_at: datetime | None = None,
    ) -> str:
        """Upload a KB source file under knowledge_bases/{kb_id}/ and return its s3_key."""
        filename = Path(local_file_path).name
        pending = self.start_file_upload(
            local_file_path,
            "knowledge_bases",
            kb_id,
            filename,
            metadata={
                "kb_id": kb_id,
                **({"original_filename": original_filename} if original_filename is not None else {}),
            },
            expected_kb_created_at=expected_kb_created_at,
        )
        try:
            return await self.await_file_upload(pending)
        except (TimeoutError, asyncio.CancelledError):
            self._observe_abandoned_file_upload(pending)
            # A creation/update owner may delete this prefix and its local
            # inputs immediately after this call fails. The blocking transfer
            # must stop writing first; preserve the original timeout/cancel.
            await self._settle_storage_write(pending.completion)
            raise

    async def _settle_storage_write(self, completion: asyncio.Task[None]) -> None:
        """Drain an owned SDK write before its caller removes storage or local files."""

        async def settle() -> None:
            with contextlib.suppress(Exception):
                await completion

        await await_cancellation_safe(settle())

    async def list_kb_files(self, kb_id: str) -> list[S3ObjectSummary]:
        """List all files for a knowledge base."""
        return await self.list_files(self._get_s3_key("knowledge_bases", kb_id, ""))

    async def download_kb_file(self, s3_key: str, local_file_path: str | None = None) -> str:
        """Download a KB file by its full S3 key. Returns local file path."""
        return await self.download_file(s3_key, local_file_path=local_file_path)

    async def purge_kb_files(self, kb_id: str) -> None:
        """Purge and verify a retired KB prefix, including revisions, markers and unfinished multipart uploads."""
        await self._purge_kb_storage(kb_id, None)

    async def purge_kb_object_keys(self, kb_id: str, object_keys: list[str]) -> None:
        """Purge exact originals and their checksum-bound slide archives; preserve every other key."""
        from framework.knowledge.kb_source_objects import (  # noqa: PLC0415  # LAYER-1: cycle, framework.knowledge.kb_source_objects imports this module at load time
            validate_kb_source_object_key,
        )

        if not object_keys:
            raise ValueError("Object purge requires at least one exact key")
        for key in object_keys:
            validate_kb_source_object_key(key, kb_id=kb_id)
        await self._purge_kb_storage(kb_id, set(object_keys))

    async def _purge_kb_storage(self, kb_id: str, selected_keys: set[str] | None) -> None:
        prefix = f"knowledge_bases/{UUID(kb_id)}/"

        def matches(key: str) -> bool:
            if selected_keys is None or key in selected_keys:
                return True
            return slide_asset_original_key(key) in selected_keys

        def purge_sync() -> None:
            client = self._get_s3_client()
            try:
                for page in client.get_paginator("list_multipart_uploads").paginate(
                    Bucket=self.bucket_name, Prefix=prefix
                ):
                    for upload in page.get("Uploads", []):
                        if not matches(upload["Key"]):
                            continue
                        args = {"Bucket": self.bucket_name, "Key": upload["Key"], "UploadId": upload["UploadId"]}
                        try:
                            client.abort_multipart_upload(**args)
                            if client.list_parts(**args).get("Parts"):
                                raise S3PurgeIncomplete("multipart_parts_retained")
                        except ClientError as error:
                            if error.response["Error"]["Code"] != "NoSuchUpload":
                                raise
                for operation, fields in (
                    ("list_object_versions", ("Versions", "DeleteMarkers")),
                    ("list_objects_v2", ("Contents",)),
                ):
                    for page in client.get_paginator(operation).paginate(Bucket=self.bucket_name, Prefix=prefix):
                        objects = [
                            {"Key": item["Key"], **({"VersionId": item["VersionId"]} if "VersionId" in item else {})}
                            for field in fields
                            for item in page.get(field, [])
                            if matches(item["Key"])
                        ]
                        for start in range(0, len(objects), _S3_DELETE_BATCH_SIZE):
                            response = client.delete_objects(
                                Bucket=self.bucket_name,
                                Delete={"Objects": objects[start : start + _S3_DELETE_BATCH_SIZE], "Quiet": True},
                            )
                            if response.get("Errors"):
                                raise S3PurgeIncomplete("object_revisions_retained")
                for operation, fields in (
                    ("list_object_versions", ("Versions", "DeleteMarkers")),
                    ("list_objects_v2", ("Contents",)),
                    ("list_multipart_uploads", ("Uploads",)),
                ):
                    for page in client.get_paginator(operation).paginate(Bucket=self.bucket_name, Prefix=prefix):
                        if any(matches(item["Key"]) for field in fields for item in page.get(field, [])):
                            raise S3PurgeIncomplete("kb_prefix_not_empty")
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code")) in _S3_BUCKET_MISSING_ERROR_CODES:
                    return
                raise

        # Do not leave a retired-prefix delete running after its job releases the activity intent.
        await await_cancellation_safe(_in_s3_pool(purge_sync))

    async def delete_kb_files(self, kb_id: str, s3_keys: list[str] | None = None) -> int:
        """Delete S3 files for a knowledge base. Returns count deleted.

        When ``s3_keys`` is None (default), enumerates all files under the KB's
        prefix and deletes them — used by full-KB cleanup. Pass an explicit
        ``s3_keys`` list to delete only specific orphan files (e.g. when
        ``replace_files`` drops a subset of documents).
        Selected PowerPoint originals also remove their checksum-bound slide
        archives after the original DELETEs complete.

        Uses S3's batch ``delete_objects`` API (up to 1000 keys per request) so a
        knowledge base with many files clears in a small number of round-trips
        instead of one DELETE per object.
        """
        slide_originals: set[str] = set()
        if s3_keys is None:
            files = await self.list_kb_files(kb_id)
            if not files:
                return 0
            keys = [f["key"] for f in files]
        else:
            keys = list(dict.fromkeys(k for k in s3_keys if k))
            if not keys:
                return 0
            slide_originals = {key for key in keys if key.lower().endswith(".pptx")}
        batch_size = 1000  # S3 delete_objects hard limit per request

        def delete_sync(batch: list[str]) -> int:
            response = self._get_s3_client().delete_objects(
                Bucket=self.bucket_name,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )
            errors = response.get("Errors") or []
            for err in errors:
                logger.warning(
                    f"S3 batch delete error for KB '{kb_id}' "
                    f"key={err.get('Key')!r}: {err.get('Code')} {err.get('Message')}",
                    event="s3.batch_delete.key_failed",
                )
            return len(batch) - len(errors)

        async def delete_keys(selected: list[str]) -> int:
            count = 0
            for start in range(0, len(selected), batch_size):
                batch = selected[start : start + batch_size]
                count += await run_with_timeout(delete_sync, batch, wrap_errors=False, _executor=get_s3_executor())
            return count

        deleted = await delete_keys(keys)
        total = len(keys)
        if slide_originals:
            # Remove originals before enumerating their archives: an in-flight
            # renderer either appears in this LIST or its post-publish original
            # check removes its own late archive. A replaced original may have
            # several checksum-bound versions. LIST this KB once, not per deck.
            assets = []
            requested_keys = set(keys)
            for item in await self.list_kb_files(kb_id):
                asset = item["key"]
                if slide_asset_original_key(asset) in slide_originals and asset not in requested_keys:
                    assets.append(asset)
            deleted += await delete_keys(assets)
            total += len(assets)
        logger.info(f"Deleted {deleted}/{total} S3 objects for KB '{kb_id}'")
        return deleted


# Tenant-scoped service cache
_tenant_s3_services: LruCache[str, S3Service] = LruCache(max_weight=256)


def get_s3_service(tenant: str) -> S3Service:
    """Get or create S3 service for a tenant.

    Args:
        tenant: Tenant name (e.g., from AuthenticatedPrincipal.tenant_name)

    Returns:
        S3Service instance for the specified tenant
    """
    tenant = validate_tenant_name(tenant)
    service = _tenant_s3_services.get(tenant)
    if service is MISSING:
        service = S3Service(tenant)
        _tenant_s3_services.set(tenant, service)
    return service
