"""
S3 service for tenant-scoped file uploads, downloads, and operations.

Each tenant gets their own S3 bucket:
  {BUCKET_PREFIX}-{ENVIRONMENT}-{tenant}-pipeline

API verified: boto3 v1.x
"""

from datetime import datetime, timezone
import mimetypes
import os
import threading
from typing import Any, Literal, overload

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from framework.database.connection import validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()
_S3_BUCKET_SAFE_TENANT_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")


def get_tenant_s3_bucket_name(
    tenant: str,
    *,
    environment: str | None = None,
    bucket_prefix: str | None = None,
) -> str:
    """Return the tenant-scoped S3 bucket name used by AgentFlow storage paths."""
    tenant = validate_tenant_name(tenant)
    if any(char not in _S3_BUCKET_SAFE_TENANT_CHARS for char in tenant):
        raise ValueError(
            "Tenant name is valid for database routing but cannot be used in tenant-scoped S3 bucket names"
        )

    effective_environment = environment if environment is not None else os.getenv("ENVIRONMENT", "dev")
    effective_bucket_prefix = bucket_prefix if bucket_prefix is not None else os.getenv("BUCKET_PREFIX", "syncly")
    return f"{effective_bucket_prefix}-{effective_environment}-{tenant}-pipeline"


class S3Service:
    """S3 service for tenant-scoped file operations."""

    def __init__(self, tenant: str):
        """Initialize S3 service for a specific tenant.

        Args:
            tenant: Tenant name (used in bucket name construction)

        Note: Bucket validation is deferred to first operation (lazy validation).
        This prevents startup failures when buckets don't exist yet.
        """
        tenant = validate_tenant_name(tenant)
        self.tenant = tenant
        self.aws_access_key_id = os.getenv("AWS_ACCESS_KEY_ID")
        self.aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY")
        self.aws_region = os.getenv("AWS_REGION", "us-east-1")

        self.bucket_name = get_tenant_s3_bucket_name(tenant)

        # Lazy validation flag
        self._bucket_validated = False
        self._bucket_exists = False
        self.s3_client = None
        self._s3_client_lock = threading.Lock()

        logger.info(f"S3Service initialized for tenant '{tenant}': bucket={self.bucket_name}")

    def _get_s3_client(self):
        """Lazily initialize S3 client to avoid boto3 credential resolution during service construction."""
        if self.s3_client is None:
            with self._s3_client_lock:
                if self.s3_client is None:
                    if self.aws_access_key_id and self.aws_secret_access_key:
                        self.s3_client = boto3.client(
                            "s3",
                            aws_access_key_id=self.aws_access_key_id,
                            aws_secret_access_key=self.aws_secret_access_key,
                            region_name=self.aws_region,
                        )
                    else:
                        self.s3_client = boto3.client("s3", region_name=self.aws_region)
        return self.s3_client

    def _ensure_bucket_validated(self) -> None:
        """
        Validate bucket exists on first operation (lazy validation).
        """
        if self._bucket_validated:
            return

        try:
            self._get_s3_client().head_bucket(Bucket=self.bucket_name)
            self._bucket_exists = True
            logger.debug(f"S3 bucket '{self.bucket_name}' validated")
        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "404":
                logger.warning(
                    f"S3 bucket '{self.bucket_name}' not found. S3 operations will fail until bucket is created."
                )
            elif error_code == "403":
                logger.warning(
                    f"Access denied to S3 bucket '{self.bucket_name}'. Check AWS credentials and bucket permissions."
                )
            else:
                logger.warning(f"Error validating S3 bucket '{self.bucket_name}': {e}")
            self._bucket_exists = False
        except NoCredentialsError:
            logger.warning("AWS credentials not configured. S3 operations will fail.")
            self._bucket_exists = False
        finally:
            self._bucket_validated = True

    async def ensure_bucket_provisioned(self) -> bool:
        """Create and harden the tenant bucket if it does not already exist.

        Returns True when this call created the bucket, and False when the
        bucket already existed.
        """

        def provision_sync() -> bool:
            client = self._get_s3_client()
            created = False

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

            client.put_public_access_block(
                Bucket=self.bucket_name,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            )
            client.put_bucket_encryption(
                Bucket=self.bucket_name,
                ServerSideEncryptionConfiguration={
                    "Rules": [
                        {
                            "ApplyServerSideEncryptionByDefault": {
                                "SSEAlgorithm": "AES256",
                            },
                        }
                    ],
                },
            )
            return created

        created = await run_with_timeout(provision_sync, timeout_type="general", wrap_errors=False)
        self._bucket_validated = True
        self._bucket_exists = True
        logger.info(f"Provisioned S3 bucket for tenant '{self.tenant}': bucket={self.bucket_name}, created={created}")
        return created

    def _get_s3_key(self, file_type: str, *path_parts: str) -> str:
        """Generate standardized S3 key."""
        if file_type not in ["attachments", "knowledge_bases", "query_results", "temp", "toolkits"]:
            raise ValueError(f"Invalid file_type '{file_type}'")
        return "/".join(str(part).strip("/") for part in [file_type] + list(path_parts) if part)

    async def upload_bytes(
        self,
        content: bytes,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload bytes to S3. Returns S3 key."""
        self._ensure_bucket_validated()
        s3_key = self._get_s3_key(file_type, *path_parts)

        upload_metadata = {
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "file_type": file_type,
            **(metadata or {}),
        }

        def _to_ascii(value: str) -> str:
            try:
                value.encode("ascii")
                return value
            except UnicodeEncodeError:
                import unicodedata

                return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")

        sanitized_metadata = {_to_ascii(str(k)): _to_ascii(str(v)) for k, v in upload_metadata.items()}

        def upload_sync():
            import io

            self._get_s3_client().upload_fileobj(
                io.BytesIO(content),
                self.bucket_name,
                s3_key,
                ExtraArgs={"ContentType": content_type, "Metadata": sanitized_metadata},
            )

        await run_with_timeout(upload_sync, timeout_type="general", wrap_errors=False)
        logger.info(f"Uploaded bytes to S3: {s3_key} ({len(content):,} bytes)")
        return s3_key

    async def upload_file(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> str:
        """Upload a file to S3. Returns S3 key."""
        self._ensure_bucket_validated()
        s3_key = self._get_s3_key(file_type, *path_parts)
        if not os.path.exists(local_file_path):
            raise FileNotFoundError(f"Local file not found: {local_file_path}")

        if content_type is None:
            content_type = mimetypes.guess_type(local_file_path)[0] or "application/octet-stream"

        upload_metadata = {
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "original_path": local_file_path,
            "file_type": file_type,
            **(metadata or {}),
        }

        def _to_ascii(value: str) -> str:
            try:
                value.encode("ascii")
                return value
            except UnicodeEncodeError:
                import unicodedata

                return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")

        sanitized_metadata = {_to_ascii(str(k)): _to_ascii(str(v)) for k, v in upload_metadata.items()}

        def upload_sync():
            with open(local_file_path, "rb") as file_obj:
                self._get_s3_client().upload_fileobj(
                    file_obj,
                    self.bucket_name,
                    s3_key,
                    ExtraArgs={"ContentType": content_type, "Metadata": sanitized_metadata},
                )

        await run_with_timeout(upload_sync, timeout_type="general", wrap_errors=False)
        logger.info(f"Uploaded to S3: {s3_key} ({os.path.getsize(local_file_path):,} bytes)")
        return s3_key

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
        """Download a file from S3. Returns local path or bytes if return_content=True."""
        self._ensure_bucket_validated()
        if return_content:

            def get_object_sync():
                return self._get_s3_client().get_object(Bucket=self.bucket_name, Key=s3_key)["Body"].read()

            return await run_with_timeout(get_object_sync, timeout_type="general", wrap_errors=False)

        if local_file_path is None:
            import tempfile

            temp_dir = tempfile.mkdtemp(prefix="agentflow_s3_")
            local_file_path = os.path.join(temp_dir, os.path.basename(s3_key))

        os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

        def download_sync():
            return self._get_s3_client().download_file(self.bucket_name, s3_key, local_file_path)

        await run_with_timeout(download_sync, timeout_type="general", wrap_errors=False)
        logger.info(f"Downloaded from S3: {s3_key}")
        return local_file_path

    async def delete_file(self, s3_key: str) -> bool:
        """Delete a file from S3. Returns True if deleted, False if not found."""
        self._ensure_bucket_validated()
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
        self._ensure_bucket_validated()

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
        self._ensure_bucket_validated()
        try:

            def head_sync():
                return self._get_s3_client().head_object(Bucket=self.bucket_name, Key=s3_key)

            await run_with_timeout(head_sync, timeout_type="general", wrap_errors=False)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
                return False
            raise

    def generate_presigned_url(self, s3_key: str, expiration: int = 3600, http_method: str = "GET") -> str:
        """Generate presigned URL for S3 file access."""
        self._ensure_bucket_validated()
        return self._get_s3_client().generate_presigned_url(
            "get_object" if http_method == "GET" else "put_object",
            Params={"Bucket": self.bucket_name, "Key": s3_key},
            ExpiresIn=expiration,
        )

    async def get_file_metadata(self, s3_key: str) -> dict[str, Any]:
        """Get metadata for a file in S3."""
        self._ensure_bucket_validated()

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

    async def upload_kb_file(
        self, kb_id: str, local_file_path: str, original_filename: str | None = None
    ) -> tuple[str, str]:
        """Upload KB file. Returns (s3_key, etag)."""
        from pathlib import Path

        filename = original_filename or Path(local_file_path).name
        s3_key = await self.upload_file(
            local_file_path,
            "knowledge_bases",
            kb_id,
            filename,
            metadata={"kb_id": kb_id, "original_filename": filename},
        )
        try:
            etag = (await self.get_file_metadata(s3_key)).get("etag", "")
        except (ConnectionError, TimeoutError, OSError):
            logger.warning(f"Could not get etag for KB file '{s3_key}'", exc_info=True)
            etag = ""
        return (s3_key, etag)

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

        Uses S3's batch ``delete_objects`` API (up to 1000 keys per request) so a
        knowledge base with many files clears in a small number of round-trips
        instead of one DELETE per object.
        """
        self._ensure_bucket_validated()
        if s3_keys is None:
            files = await self.list_kb_files(kb_id)
            if not files:
                return 0
            keys = [f["key"] for f in files]
        else:
            keys = [k for k in s3_keys if k]
            if not keys:
                return 0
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

        deleted = 0
        for start in range(0, len(keys), batch_size):
            batch = keys[start : start + batch_size]
            deleted += await run_with_timeout(delete_sync, batch, timeout_type="general", wrap_errors=False)
        logger.info(f"Deleted {deleted}/{len(keys)} S3 objects for KB '{kb_id}'")
        return deleted


# Tenant-scoped service cache
_tenant_s3_services: dict[str, S3Service] = {}


def get_s3_service(tenant: str) -> S3Service:
    """Get or create S3 service for a tenant.

    Args:
        tenant: Tenant name (e.g., from Auth0User.tenant_name)

    Returns:
        S3Service instance for the specified tenant
    """
    tenant = validate_tenant_name(tenant)
    if tenant not in _tenant_s3_services:
        _tenant_s3_services[tenant] = S3Service(tenant)
    return _tenant_s3_services[tenant]
