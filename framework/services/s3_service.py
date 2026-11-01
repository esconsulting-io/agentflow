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
from datetime import datetime, timedelta, timezone
import hashlib
import mimetypes
import os
from pathlib import Path, PurePosixPath
import threading
import time
from typing import Any, Literal, overload
import unicodedata
from urllib.parse import urlparse

import boto3
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError as BotoCoreConnectionError,
    HTTPClientError,
)

from framework.database.connection import validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.timeout_utils import DEFAULT_TIMEOUTS, run_with_timeout

logger = get_logger()
_S3_BUCKET_SAFE_TENANT_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
_S3_BUCKET_MAX_LENGTH = 63
_S3_BUCKET_HASH_LENGTH = 8
_S3_OBJECT_MISSING_ERROR_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
_S3_BUCKET_MISSING_ERROR_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_S3_RETRYABLE_ERROR_CODES = frozenset(
    {
        "408",
        "429",
        "500",
        "502",
        "503",
        "504",
        "InternalError",
        "RequestTimeout",
        "RequestTimeoutException",
        "ServiceUnavailable",
        "SlowDown",
        "Throttling",
        "ThrottlingException",
    }
)
_S3_DELETE_BATCH_SIZE = 1000
_TENANT_BUCKET_DELETE_TIMEOUT_SECONDS = 600
_DEFAULT_BUCKET_PREFIX = "agentflow"
_TEMP_OBJECT_LIFECYCLE_RULE_ID = "agentflow-temporary-object-retention"
_LOCAL_S3_COMPATIBILITY_ENVIRONMENTS = {"dev", "development", "local", "test", "testing"}
_LOOPBACK_S3_COMPATIBILITY_HOSTS = {"127.0.0.1", "::1", "localhost"}
_UNSUPPORTED_S3_HARDENING_ERROR_CODES = {"MalformedXML", "NotImplemented", "XNotImplemented"}
_ARCHIVE_STORAGE_CLASSES = {"DEEP_ARCHIVE", "GLACIER"}
_TEMPORARY_RETENTION_VALIDATION_TTL_SECONDS = 60.0


def _temporary_object_retention_days(retention_days: int | None = None) -> int:
    """Keep retained inputs beyond their configured retry window."""
    if retention_days is None:
        from config.settings import KB_CREATION_RETENTION_DAYS

        retention_days = KB_CREATION_RETENTION_DAYS
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        raise ValueError("KB creation retention days must be a positive integer")
    from config.settings import KB_CREATION_STORAGE_RETENTION_GRACE_DAYS

    return retention_days + KB_CREATION_STORAGE_RETENTION_GRACE_DAYS


def _lifecycle_rule_prefix(rule: dict[str, Any]) -> str | None:
    """Return the effective prefix for an S3 lifecycle rule."""
    legacy_prefix = rule.get("Prefix")
    if isinstance(legacy_prefix, str):
        return legacy_prefix
    rule_filter = rule.get("Filter")
    if not rule_filter:
        return ""
    if not isinstance(rule_filter, dict):
        return ""
    direct_prefix = rule_filter.get("Prefix")
    if isinstance(direct_prefix, str):
        return direct_prefix
    conjunction = rule_filter.get("And")
    if isinstance(conjunction, dict):
        if isinstance(conjunction.get("Prefix"), str):
            return conjunction["Prefix"]
        if conjunction.get("Tags"):
            return None
    if rule_filter.get("Tag"):
        return None
    return ""


def _rule_overlaps_temporary_objects(rule: dict[str, Any]) -> bool:
    prefix = _lifecycle_rule_prefix(rule)
    if prefix is None:
        return False
    return "temp/".startswith(prefix) or prefix.startswith("temp/")


def _assert_no_shorter_temporary_object_rule(
    lifecycle_rules: list[dict[str, Any]],
    *,
    required_days: int,
) -> None:
    """Reject enabled rules that could delete retained inputs too early."""
    minimum_safe_date = datetime.now(timezone.utc) + timedelta(days=required_days)
    for rule in lifecycle_rules:
        if rule.get("Status") != "Enabled":
            continue
        if not _rule_overlaps_temporary_objects(rule):
            continue
        if rule.get("ID") != _TEMP_OBJECT_LIFECYCLE_RULE_ID:
            expiration = rule.get("Expiration")
            if isinstance(expiration, dict):
                days = expiration.get("Days")
                expiry_date = expiration.get("Date")
                if isinstance(days, int) and not isinstance(days, bool) and days < required_days:
                    raise RuntimeError(
                        f"S3 lifecycle rule '{rule.get('ID', '<unnamed>')}' expires temp/ objects after "
                        f"{days} days, before the required {required_days}-day retention"
                    )
                if isinstance(expiry_date, datetime) and expiry_date <= minimum_safe_date:
                    raise RuntimeError(
                        f"S3 lifecycle rule '{rule.get('ID', '<unnamed>')}' expires temp/ objects before "
                        "the durable creation retention window closes"
                    )
            noncurrent = rule.get("NoncurrentVersionExpiration")
            if isinstance(noncurrent, dict):
                noncurrent_days = noncurrent.get("NoncurrentDays")
                if (
                    isinstance(noncurrent_days, int)
                    and not isinstance(noncurrent_days, bool)
                    and noncurrent_days < required_days
                ):
                    raise RuntimeError(
                        f"S3 lifecycle rule '{rule.get('ID', '<unnamed>')}' expires noncurrent temp/ objects after "
                        f"{noncurrent_days} days, before the required {required_days}-day retention"
                    )
        transition_groups = (
            ("Transitions", "Days", "Date"),
            ("NoncurrentVersionTransitions", "NoncurrentDays", None),
        )
        for group_name, days_key, date_key in transition_groups:
            transitions = rule.get(group_name)
            if not isinstance(transitions, list):
                continue
            for transition in transitions:
                if not isinstance(transition, dict) or transition.get("StorageClass") not in _ARCHIVE_STORAGE_CLASSES:
                    continue
                transition_days = transition.get(days_key)
                if (
                    isinstance(transition_days, int)
                    and not isinstance(transition_days, bool)
                    and transition_days < required_days
                ):
                    raise RuntimeError(
                        f"S3 lifecycle rule '{rule.get('ID', '<unnamed>')}' archives temp/ objects after "
                        f"{transition_days} days, before the required {required_days}-day retention"
                    )
                transition_date = transition.get(date_key) if date_key is not None else None
                if isinstance(transition_date, datetime) and transition_date <= minimum_safe_date:
                    raise RuntimeError(
                        f"S3 lifecycle rule '{rule.get('ID', '<unnamed>')}' archives temp/ objects before "
                        "the durable creation retention window closes"
                    )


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


def is_s3_bucket_missing_error(error: Exception) -> bool:
    """Return whether an S3 operation failed because its tenant bucket is absent."""
    if not isinstance(error, ClientError):
        return False
    error_code = str(error.response.get("Error", {}).get("Code", ""))
    return error_code in _S3_BUCKET_MISSING_ERROR_CODES


def is_s3_transport_error(error: BotoCoreError) -> bool:
    """Return whether a botocore failure represents transient network transport."""
    return isinstance(error, (BotoCoreConnectionError, HTTPClientError))


def is_s3_error_retryable(error: ClientError) -> bool:
    """Classify S3 failures without encouraging retries for operator faults."""
    error_code = str(error.response.get("Error", {}).get("Code", ""))
    status_code = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return error_code in _S3_RETRYABLE_ERROR_CODES or status_code in {408, 429, 500, 502, 503, 504}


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
    effective_environment = environment if environment is not None else os.getenv("ENVIRONMENT", "dev")
    effective_bucket_prefix = bucket_prefix if bucket_prefix is not None else os.getenv("BUCKET_PREFIX")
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
        self.aws_access_key_id = os.getenv("AWS_ACCESS_KEY_ID")
        self.aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY")
        self.aws_session_token = os.getenv("AWS_SESSION_TOKEN")
        self.aws_region = os.getenv("AWS_REGION", "us-east-1")

        resolved_endpoint = endpoint_url or os.getenv("S3_ENDPOINT_URL") or os.getenv("AWS_ENDPOINT_URL_S3") or None
        self.endpoint_url = resolved_endpoint if resolved_endpoint else None

        self.bucket_name = get_tenant_s3_bucket_name(tenant)

        self.s3_client = None
        self._s3_client_lock = threading.Lock()
        self._temporary_retention_valid_until = 0.0

        log_parts = [f"bucket={self.bucket_name}"]
        if self.endpoint_url:
            log_parts.append(f"endpoint_url={self.endpoint_url}")
        logger.info(f"S3Service initialized for tenant '{tenant}': " + ", ".join(log_parts))

    def _client_kwargs(self) -> dict[str, Any]:
        """Build the kwargs for ``boto3.client('s3', ...)`` based on configured settings."""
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
                    self.s3_client = boto3.client("s3", **self._client_kwargs())
        return self.s3_client

    async def ensure_bucket_provisioned(
        self,
        *,
        temp_object_retention_days: int | None = None,
        create_if_missing: bool = True,
        reconcile_bucket_hardening: bool = True,
        configure_temp_lifecycle: bool | None = None,
    ) -> bool:
        """Create and harden the tenant bucket if it does not already exist.

        Returns True when this call created the bucket, and False when the
        bucket already existed.
        """

        def provision_sync() -> bool:
            client = self._get_s3_client()
            created = False

            def is_local_unsupported(error: ClientError) -> bool:
                error_code = str(error.response.get("Error", {}).get("Code", ""))
                environment = os.getenv("ENVIRONMENT", "").strip().lower()
                allow_unhardened = os.getenv("S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT", "").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                    "on",
                }
                endpoint_host = urlparse(self.endpoint_url or "").hostname
                configured_hosts = {
                    host.strip().lower()
                    for host in os.getenv("S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS", "").split(",")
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
                            f"Local S3 endpoint does not support {operation}; bucket={self.bucket_name}, "
                            f"error_code={error_code}"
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
                            f"Local S3 endpoint does not support inspecting {operation}; "
                            f"bucket={self.bucket_name}, error_code={error_code}"
                        )
                        return False
                    raise

            try:
                client.head_bucket(Bucket=self.bucket_name)
            except ClientError as e:
                error_code = e.response["Error"]["Code"]
                if error_code in ("404", "NoSuchBucket", "NotFound"):
                    if not create_if_missing:
                        raise TenantStorageNotProvisioned(self.tenant, self.bucket_name) from e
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

            public_access_configuration: Any | None = None
            encryption_configuration: Any | None = None
            if not created:
                if not reconcile_bucket_hardening:
                    public_access_configuration = inspect_hardening(
                        "public-access blocking",
                        lambda: client.get_public_access_block(Bucket=self.bucket_name),
                        missing_error_codes={"NoSuchPublicAccessBlockConfiguration", "NoSuchPublicAccessBlock"},
                    )
                encryption_configuration = inspect_hardening(
                    "bucket encryption",
                    lambda: client.get_bucket_encryption(Bucket=self.bucket_name),
                    missing_error_codes={"ServerSideEncryptionConfigurationNotFoundError", "NoSuchBucketEncryption"},
                )

            public_access_block = (
                public_access_configuration.get("PublicAccessBlockConfiguration", {})
                if isinstance(public_access_configuration, dict)
                else {}
            )
            public_access_is_hardened = all(
                public_access_block.get(key) is True
                for key in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
            )
            should_write_public_access = created or reconcile_bucket_hardening or public_access_configuration is None
            should_write_public_access = should_write_public_access or (
                isinstance(public_access_configuration, dict) and not public_access_is_hardened
            )
            # Existing encryption is authoritative. In particular, never
            # replace a tenant's SSE-KMS key with the AES256 default.
            should_write_encryption = created or encryption_configuration is None

            if should_write_public_access:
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
            should_configure_lifecycle = configure_temp_lifecycle
            if should_configure_lifecycle is None:
                from config.settings import KB_CREATION_OPERATIONS_ENABLED

                should_configure_lifecycle = KB_CREATION_OPERATIONS_ENABLED
            if not should_configure_lifecycle:
                return created
            try:
                lifecycle = client.get_bucket_lifecycle_configuration(Bucket=self.bucket_name)
                lifecycle_rules = list(lifecycle.get("Rules") or [])
                transition_default = lifecycle.get("TransitionDefaultMinimumObjectSize")
            except ClientError as error:
                error_code = str(error.response.get("Error", {}).get("Code", ""))
                if error_code != "NoSuchLifecycleConfiguration":
                    raise
                lifecycle_rules = []
                transition_default = None
            managed_rule = next(
                (rule for rule in lifecycle_rules if rule.get("ID") == _TEMP_OBJECT_LIFECYCLE_RULE_ID),
                None,
            )
            required_expiration_days = _temporary_object_retention_days(temp_object_retention_days)
            requested_expiration_days = required_expiration_days
            existing_expiration_days = (
                managed_rule.get("Expiration", {}).get("Days") if isinstance(managed_rule, dict) else None
            )
            if (
                isinstance(existing_expiration_days, int)
                and not isinstance(existing_expiration_days, bool)
                and isinstance(managed_rule, dict)
                and _rule_overlaps_temporary_objects(managed_rule)
            ):
                requested_expiration_days = max(requested_expiration_days, existing_expiration_days)
            _assert_no_shorter_temporary_object_rule(
                lifecycle_rules,
                required_days=required_expiration_days,
            )
            desired_rule = {
                "ID": _TEMP_OBJECT_LIFECYCLE_RULE_ID,
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Expiration": {"Days": requested_expiration_days},
                "NoncurrentVersionExpiration": {"NoncurrentDays": requested_expiration_days},
            }
            if managed_rule == desired_rule:
                return created
            lifecycle_rules = [rule for rule in lifecycle_rules if rule.get("ID") != _TEMP_OBJECT_LIFECYCLE_RULE_ID]
            lifecycle_rules.append(desired_rule)
            lifecycle_configuration: dict[str, Any] = {"Rules": lifecycle_rules}
            lifecycle_put_kwargs: dict[str, Any] = {
                "Bucket": self.bucket_name,
                "LifecycleConfiguration": lifecycle_configuration,
            }
            if transition_default is not None:
                lifecycle_put_kwargs["TransitionDefaultMinimumObjectSize"] = transition_default
            client.put_bucket_lifecycle_configuration(**lifecycle_put_kwargs)
            return created

        created = await run_with_timeout(provision_sync, timeout_type="general", wrap_errors=False)
        logger.info(f"Provisioned S3 bucket for tenant '{self.tenant}': bucket={self.bucket_name}, created={created}")
        return created

    async def validate_temporary_object_retention(self, *, retention_days: int | None = None) -> None:
        """Fail closed unless the bucket retains ``temp/`` for the retry window."""
        if time.monotonic() < self._temporary_retention_valid_until:
            return
        required_days = _temporary_object_retention_days(retention_days)

        def validate_sync() -> None:
            client = self._get_s3_client()
            try:
                lifecycle = client.get_bucket_lifecycle_configuration(Bucket=self.bucket_name)
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code", "")) == "NoSuchLifecycleConfiguration":
                    raise RuntimeError("Tenant storage is missing the durable creation lifecycle rule") from error
                raise
            lifecycle_rules = list(lifecycle.get("Rules") or [])
            managed_rule = next(
                (
                    rule
                    for rule in lifecycle_rules
                    if rule.get("ID") == _TEMP_OBJECT_LIFECYCLE_RULE_ID and rule.get("Status") == "Enabled"
                ),
                None,
            )
            managed_days = managed_rule.get("Expiration", {}).get("Days") if isinstance(managed_rule, dict) else None
            if not isinstance(managed_days, int) or isinstance(managed_days, bool) or managed_days < required_days:
                raise RuntimeError(
                    "Tenant storage lifecycle retention is shorter than the durable creation retry window"
                )
            _assert_no_shorter_temporary_object_rule(lifecycle_rules, required_days=required_days)

        try:
            await run_with_timeout(validate_sync, timeout_type="general", wrap_errors=False)
        except ClientError as error:
            if is_s3_bucket_missing_error(error):
                raise TenantStorageNotProvisioned(self.tenant, self.bucket_name) from error
            raise TenantStorageUnavailable(
                self.tenant,
                self.bucket_name,
                "retention policy could not be verified.",
                retryable=is_s3_error_retryable(error),
            ) from error
        except (BotoCoreError, TimeoutError) as error:
            raise TenantStorageUnavailable(
                self.tenant,
                self.bucket_name,
                "retention policy could not be verified.",
                retryable=isinstance(error, TimeoutError)
                or (isinstance(error, BotoCoreError) and is_s3_transport_error(error)),
            ) from error
        except RuntimeError as error:
            raise TenantStorageUnavailable(
                self.tenant,
                self.bucket_name,
                f"is not configured for durable creation: {error}",
                retryable=False,
            ) from error
        self._temporary_retention_valid_until = time.monotonic() + _TEMPORARY_RETENTION_VALIDATION_TTL_SECONDS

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
            import io

            self._get_s3_client().upload_fileobj(
                io.BytesIO(content),
                self.bucket_name,
                s3_key,
                ExtraArgs={"ContentType": content_type, "Metadata": sanitized_metadata},
            )

        await self._run_upload(upload_sync)
        logger.info(f"Uploaded bytes to S3: {s3_key} ({len(content):,} bytes)")
        return s3_key

    async def _run_upload(self, upload_sync: Callable[[], None]) -> None:
        """Run one blocking upload, naming a missing tenant bucket for what it is."""
        completion = asyncio.create_task(asyncio.to_thread(upload_sync))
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

    async def upload_bytes_if_absent(self, content: bytes, s3_key: str, *, content_type: str) -> bool:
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

        await self._run_upload(upload_sync)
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

        return await run_with_timeout(read_sync, timeout_type="general", wrap_errors=False)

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
                    f"tenant={self.tenant}, key={pending.s3_key}, error_type={type(error).__name__}"
                )

        pending.completion.add_done_callback(observe)

    def start_file_upload(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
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

        completion = asyncio.create_task(asyncio.to_thread(upload_sync))
        return PendingS3FileUpload(
            s3_key=s3_key,
            local_file_path=local_file_path,
            completion=completion,
        )

    async def await_file_upload(
        self,
        pending: PendingS3FileUpload,
        *,
        timeout: float | None = None,
    ) -> str:
        """Wait for an upload deadline without cancelling executor work."""
        if timeout is None:
            timeout = DEFAULT_TIMEOUTS["general"]
        try:
            await asyncio.wait_for(asyncio.shield(pending.completion), timeout=timeout)
        except ClientError as error:
            error_code = str(error.response.get("Error", {}).get("Code", ""))
            if error_code in _S3_BUCKET_MISSING_ERROR_CODES:
                raise TenantStorageNotProvisioned(self.tenant, self.bucket_name) from error
            raise
        # codeql[py/path-injection]
        size = Path(pending.local_file_path).stat().st_size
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

            return await run_with_timeout(get_object_sync, timeout_type="general", wrap_errors=False)

        owns_temp_file = False
        if local_file_path is None:
            import tempfile

            fd, local_file_path = tempfile.mkstemp(
                prefix="agentflow_s3_",
                suffix=Path(PurePosixPath(s3_key).name).suffix,
            )
            os.close(fd)
            owns_temp_file = True

        Path(local_file_path).parent.mkdir(parents=True, exist_ok=True)

        def download_sync():
            return self._get_s3_client().download_file(self.bucket_name, s3_key, local_file_path)

        completion = asyncio.create_task(asyncio.to_thread(download_sync))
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
                    logger.warning("Failed to clean up temporary S3 download", exc_info=True)
            raise
        logger.info(f"Downloaded from S3: {s3_key}")
        return local_file_path

    async def delete_file(self, s3_key: str) -> bool:
        """Delete a file from S3. Returns True if deleted, False if not found."""
        try:

            def delete_sync():
                return self._get_s3_client().delete_object(Bucket=self.bucket_name, Key=s3_key)

            await run_with_timeout(delete_sync, timeout_type="general", wrap_errors=False)
            logger.info(f"Deleted from S3: {s3_key}")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                return False
            raise

    async def list_files(self, prefix: str = "", max_keys: int | None = None) -> list[dict[str, Any]]:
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

        objects = await run_with_timeout(list_sync, timeout_type="general", wrap_errors=False)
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

            await run_with_timeout(head_sync, timeout_type="general", wrap_errors=False)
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

    async def get_file_metadata(self, s3_key: str) -> dict[str, Any]:
        """Get metadata for a file in S3."""

        def head_sync():
            return self._get_s3_client().head_object(Bucket=self.bucket_name, Key=s3_key)

        response = await run_with_timeout(head_sync, timeout_type="general", wrap_errors=False)
        return {
            "key": s3_key,
            "size": response["ContentLength"],
            "last_modified": response["LastModified"].isoformat(),
            "content_type": response.get("ContentType", "application/octet-stream"),
            "etag": response["ETag"].strip('"'),
            "metadata": response.get("Metadata", {}),
        }

    async def upload_kb_file(self, kb_id: str, local_file_path: str, *, original_filename: str | None = None) -> str:
        """Upload a KB source file under knowledge_bases/{kb_id}/ and return its s3_key."""
        from pathlib import Path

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

    async def list_kb_files(self, kb_id: str) -> list[dict[str, Any]]:
        """List all files for a knowledge base."""
        return await self.list_files(self._get_s3_key("knowledge_bases", kb_id, ""))

    async def download_kb_file(self, s3_key: str, local_file_path: str | None = None) -> str:
        """Download a KB file by its full S3 key. Returns local file path."""
        return await self.download_file(s3_key, local_file_path=local_file_path)

    async def delete_kb_files(self, kb_id: str, s3_keys: list[str] | None = None) -> int:
        """Delete S3 files for a knowledge base. Returns count deleted.

        When ``s3_keys`` is None (default), enumerates all files under the KB's
        prefix and deletes them — used by full-KB cleanup. Pass an explicit
        ``s3_keys`` list to delete only specific orphan files (e.g. when
        ``replace_files`` / ``remove_files`` drops a subset of documents).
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
                    f"key={err.get('Key')!r}: {err.get('Code')} {err.get('Message')}"
                )
            return len(batch) - len(errors)

        async def delete_keys(selected: list[str]) -> int:
            count = 0
            for start in range(0, len(selected), batch_size):
                batch = selected[start : start + batch_size]
                count += await run_with_timeout(delete_sync, batch, timeout_type="general", wrap_errors=False)
            return count

        deleted = await delete_keys(keys)
        total = len(keys)
        if slide_originals:
            from framework.knowledge.sources.slide_deck import ASSET_SUFFIX

            # Remove originals before enumerating their archives: an in-flight
            # renderer either appears in this LIST or its post-publish original
            # check removes its own late archive. A replaced original may have
            # several checksum-bound versions. LIST this KB once, not per deck.
            assets = []
            requested_keys = set(keys)
            for item in await self.list_kb_files(kb_id):
                asset = item["key"]
                if not asset.endswith(ASSET_SUFFIX):
                    continue
                original, _, checksum = asset[: -len(ASSET_SUFFIX)].rpartition(".")
                if (
                    original in slide_originals
                    and asset not in requested_keys
                    and len(checksum) == 64
                    and all(character in "0123456789abcdef" for character in checksum)
                ):
                    assets.append(asset)
            deleted += await delete_keys(assets)
            total += len(assets)
        logger.info(f"Deleted {deleted}/{total} S3 objects for KB '{kb_id}'")
        return deleted


# Tenant-scoped service cache
_tenant_s3_services: dict[str, S3Service] = {}


def get_s3_service(tenant: str) -> S3Service:
    """Get or create S3 service for a tenant.

    Args:
        tenant: Tenant name (e.g., from AuthenticatedPrincipal.tenant_name)

    Returns:
        S3Service instance for the specified tenant
    """
    tenant = validate_tenant_name(tenant)
    if tenant not in _tenant_s3_services:
        _tenant_s3_services[tenant] = S3Service(tenant)
    return _tenant_s3_services[tenant]
