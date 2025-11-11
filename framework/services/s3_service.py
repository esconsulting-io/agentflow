"""
S3 File Storage Service

Centralized service for managing file uploads, downloads, and operations with AWS S3.
Supports attachments, knowledge base files, and query results.
"""

import asyncio
import mimetypes
import os
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class S3Service:
    """
    Centralized S3 service for all file operations.

    Handles the complete file lifecycle:
    - Upload files to S3 with proper naming and metadata
    - Download files from S3 to local temp or memory
    - Delete files and cleanup
    - List and search files
    - Generate presigned URLs for direct access
    """

    def __init__(self):
        """Initialize S3 service with environment configuration."""
        self.bucket_name = os.getenv("BUCKET", "syncly-dev-syncly-pipeline")
        self.aws_access_key_id = os.getenv("AWS_ACCESS_KEY_ID")
        self.aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY")
        self.aws_region = os.getenv("AWS_REGION", "us-east-1")

        # Check if we have explicit credentials, otherwise use default AWS credential chain
        if not self.bucket_name:
            raise ValueError("Missing S3 bucket configuration. Please set BUCKET environment variable.")

        # If credentials are provided explicitly, use them
        if self.aws_access_key_id and self.aws_secret_access_key:
            use_explicit_credentials = True
        else:
            use_explicit_credentials = False
            logger.info("Using default AWS credential chain for S3 access")

        # Initialize S3 client
        if use_explicit_credentials:
            self.s3_client = boto3.client(
                "s3",
                aws_access_key_id=self.aws_access_key_id,
                aws_secret_access_key=self.aws_secret_access_key,
                region_name=self.aws_region,
            )
        else:
            # Use default AWS credential chain (env vars, ~/.aws/, IAM roles, etc.)
            self.s3_client = boto3.client(
                "s3",
                region_name=self.aws_region,
            )

        # Test connection
        self._test_connection()

        logger.info(f"S3Service initialized for bucket: {self.bucket_name}")

    def _test_connection(self) -> None:
        """Test S3 connection and bucket access."""
        try:
            self.s3_client.head_bucket(Bucket=self.bucket_name)
            logger.info(f"Successfully connected to S3 bucket: {self.bucket_name}")
        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "404":
                raise ValueError(f"S3 bucket '{self.bucket_name}' not found") from e
            elif error_code == "403":
                raise ValueError(f"Access denied to S3 bucket '{self.bucket_name}'") from e
            else:
                raise ValueError(f"Error connecting to S3: {e}") from e
        except NoCredentialsError as e:
            raise ValueError("Invalid AWS credentials") from e

    def _get_s3_key(self, file_type: str, *path_parts: str) -> str:
        """
        Generate standardized S3 key for file organization.

        Args:
            file_type: Type of file (attachments, knowledge_bases, query_results)
            *path_parts: Path components to build the key

        Returns:
            Properly formatted S3 key
        """
        # Ensure file_type is valid
        valid_types = ["attachments", "knowledge_bases", "query_results", "temp"]
        if file_type not in valid_types:
            raise ValueError(f"Invalid file_type '{file_type}'. Must be one of: {valid_types}")

        # Build path with proper separators
        key_parts = [file_type] + list(path_parts)
        s3_key = "/".join(str(part).strip("/") for part in key_parts if part)

        return s3_key

    async def upload_file(
        self,
        local_file_path: str,
        file_type: str,
        *path_parts: str,
        metadata: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> str:
        """
        Upload a file to S3.

        Args:
            local_file_path: Path to local file to upload
            file_type: Type of file (attachments, knowledge_bases, query_results)
            *path_parts: Path components for S3 organization
            metadata: Optional metadata to attach to the file
            content_type: Optional content type override

        Returns:
            S3 key where file was uploaded

        Example:
            # Upload attachment
            key = await s3.upload_file(
                "/tmp/doc.pdf",
                "attachments",
                "universal",
                "conv_123",
                "doc.pdf"
            )
        """
        s3_key = self._get_s3_key(file_type, *path_parts)

        if not os.path.exists(local_file_path):
            raise FileNotFoundError(f"Local file not found: {local_file_path}")

        # Determine content type
        if content_type is None:
            content_type, _ = mimetypes.guess_type(local_file_path)
            content_type = content_type or "application/octet-stream"

        # Prepare metadata (S3 only accepts ASCII metadata; sanitize values)
        upload_metadata = {
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "original_path": local_file_path,
            "file_type": file_type,
        }
        if metadata:
            upload_metadata.update(metadata)

        # Sanitize metadata to ASCII-only
        def _to_ascii(value: str) -> str:
            try:
                value.encode("ascii")
                return value
            except Exception:
                import unicodedata

                return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")

        sanitized_metadata: dict[str, str] = {}
        for k, v in upload_metadata.items():
            ak = _to_ascii(str(k))
            av = _to_ascii(str(v))
            sanitized_metadata[ak] = av

        try:
            # Upload file
            def upload_sync():
                with open(local_file_path, "rb") as file_obj:
                    self.s3_client.upload_fileobj(
                        file_obj,
                        self.bucket_name,
                        s3_key,
                        ExtraArgs={
                            "ContentType": content_type,
                            "Metadata": sanitized_metadata,
                        },
                    )

            # Run upload in thread to avoid blocking
            await asyncio.to_thread(upload_sync)

            file_size = os.path.getsize(local_file_path)
            logger.info(f"Uploaded file to S3: {s3_key} ({file_size:,} bytes)")

            return s3_key

        except Exception as e:
            logger.error(f"Error uploading file to S3: {e}")
            raise

    async def download_file(
        self,
        s3_key: str,
        local_file_path: str | None = None,
        return_content: bool = False,
    ) -> str | bytes:
        """
        Download a file from S3.

        Args:
            s3_key: S3 key of file to download
            local_file_path: Optional local path to save file. If None, creates temp file.
            return_content: If True, returns file content as bytes instead of file path.

        Returns:
            Path to downloaded local file OR file content as bytes (if return_content=True)
        """
        try:
            # If return_content is True, get the file content directly
            if return_content:

                def get_object_sync():
                    response = self.s3_client.get_object(Bucket=self.bucket_name, Key=s3_key)
                    return response["Body"].read()

                content = await asyncio.to_thread(get_object_sync)
                logger.info(f"Retrieved file content from S3: {s3_key}")
                return content

            # Otherwise, download to file (existing behavior)
            # Create local path if not provided
            if local_file_path is None:
                # Create temp file with original extension
                file_name = os.path.basename(s3_key)
                temp_dir = "uploads/temp"
                os.makedirs(temp_dir, exist_ok=True)
                local_file_path = os.path.join(temp_dir, file_name)

            # Ensure directory exists
            os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

            # Download file
            def download_sync():
                self.s3_client.download_file(self.bucket_name, s3_key, local_file_path)

            await asyncio.to_thread(download_sync)

            logger.info(f"Downloaded file from S3: {s3_key} -> {local_file_path}")
            return local_file_path

        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                raise FileNotFoundError(f"File not found in S3: {s3_key}") from e
            else:
                logger.error(f"Error downloading file from S3: {e}")
                raise
        except Exception as e:
            logger.error(f"Error downloading file from S3: {e}")
            raise

    async def delete_file(self, s3_key: str) -> bool:
        """
        Delete a file from S3.

        Args:
            s3_key: S3 key of file to delete

        Returns:
            True if deleted successfully, False if file didn't exist
        """
        try:

            def delete_sync():
                self.s3_client.delete_object(Bucket=self.bucket_name, Key=s3_key)

            await asyncio.to_thread(delete_sync)

            logger.info(f"Deleted file from S3: {s3_key}")
            return True

        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                logger.warning(f"File not found for deletion: {s3_key}")
                return False
            else:
                logger.error(f"Error deleting file from S3: {e}")
                raise
        except Exception as e:
            logger.error(f"Error deleting file from S3: {e}")
            raise

    async def list_files(self, prefix: str = "", max_keys: int = 1000) -> list[dict[str, Any]]:
        """
        List files in S3 with optional prefix filter.

        Args:
            prefix: S3 key prefix to filter by
            max_keys: Maximum number of files to return

        Returns:
            List of file information dictionaries
        """
        try:

            def list_sync():
                response = self.s3_client.list_objects_v2(Bucket=self.bucket_name, Prefix=prefix, MaxKeys=max_keys)
                return response.get("Contents", [])

            objects = await asyncio.to_thread(list_sync)

            files = []
            for obj in objects:
                files.append(
                    {
                        "key": obj["Key"],
                        "size": obj["Size"],
                        "last_modified": obj["LastModified"].isoformat(),
                        "etag": obj["ETag"].strip('"'),
                    }
                )

            logger.debug(f"Listed {len(files)} files with prefix: {prefix}")
            return files

        except Exception as e:
            logger.error(f"Error listing files from S3: {e}")
            raise

    async def file_exists(self, s3_key: str) -> bool:
        """
        Check if a file exists in S3.

        Args:
            s3_key: S3 key to check

        Returns:
            True if file exists, False otherwise
        """
        try:

            def head_sync():
                self.s3_client.head_object(Bucket=self.bucket_name, Key=s3_key)

            await asyncio.to_thread(head_sync)
            return True

        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            else:
                logger.error(f"Error checking file existence: {e}")
                raise
        except Exception as e:
            logger.error(f"Error checking file existence: {e}")
            raise

    def generate_presigned_url(self, s3_key: str, expiration: int = 3600, http_method: str = "GET") -> str:
        """
        Generate a presigned URL for S3 file access.

        Args:
            s3_key: S3 key of the file
            expiration: URL expiration time in seconds (default: 1 hour)
            http_method: HTTP method ('GET' for download, 'PUT' for upload)

        Returns:
            Presigned URL string
        """
        try:
            url = self.s3_client.generate_presigned_url(
                "get_object" if http_method == "GET" else "put_object",
                Params={"Bucket": self.bucket_name, "Key": s3_key},
                ExpiresIn=expiration,
            )

            logger.debug(f"Generated presigned URL for: {s3_key}")
            return url

        except Exception as e:
            logger.error(f"Error generating presigned URL: {e}")
            raise

    async def get_file_metadata(self, s3_key: str) -> dict[str, Any]:
        """
        Get metadata for a file in S3.

        Args:
            s3_key: S3 key of the file

        Returns:
            File metadata dictionary
        """
        try:

            def head_sync():
                return self.s3_client.head_object(Bucket=self.bucket_name, Key=s3_key)

            response = await asyncio.to_thread(head_sync)

            return {
                "key": s3_key,
                "size": response["ContentLength"],
                "last_modified": response["LastModified"].isoformat(),
                "content_type": response.get("ContentType", "application/octet-stream"),
                "etag": response["ETag"].strip('"'),
                "metadata": response.get("Metadata", {}),
            }

        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                raise FileNotFoundError(f"File not found in S3: {s3_key}") from e
            else:
                logger.error(f"Error getting file metadata: {e}")
                raise
        except Exception as e:
            logger.error(f"Error getting file metadata: {e}")
            raise

    # Knowledge Base specific convenience methods
    
    async def upload_kb_file(
        self,
        kb_id: str,
        local_file_path: str,
        original_filename: str | None = None
    ) -> tuple[str, str]:
        """
        Upload a file for a knowledge base.
        
        Args:
            kb_id: Knowledge base UUID
            local_file_path: Local path to file
            original_filename: Original filename (if different from local path)
            
        Returns:
            Tuple of (s3_key, etag)
        """
        from pathlib import Path
        
        filename = original_filename or Path(local_file_path).name
        
        s3_key = await self.upload_file(
            local_file_path,
            "knowledge_bases",
            kb_id,
            filename,
            metadata={"kb_id": kb_id, "original_filename": filename}
        )
        
        # Get etag from S3 metadata
        try:
            file_meta = await self.get_file_metadata(s3_key)
            etag = file_meta.get("etag", "")
        except:
            etag = ""
        
        return (s3_key, etag)
    
    async def download_kb_file(self, s3_key: str, local_dir: str | None = None) -> str:
        """
        Download a KB file from S3 to temporary location.
        
        Args:
            s3_key: S3 key of the file
            local_dir: Optional local directory (defaults to temp)
            
        Returns:
            Local file path
        """
        return await self.download_file(s3_key, local_dir)
    
    async def delete_kb_file(self, s3_key: str) -> bool:
        """
        Delete a KB file from S3.
        
        Args:
            s3_key: S3 key of the file
            
        Returns:
            True if deleted successfully
        """
        return await self.delete_file(s3_key)
    
    async def list_kb_files(self, kb_id: str) -> list[dict[str, Any]]:
        """
        List all files for a knowledge base.
        
        Args:
            kb_id: Knowledge base UUID
            
        Returns:
            List of file metadata dicts
        """
        prefix = self._get_s3_key("knowledge_bases", kb_id, "")
        return await self.list_files(prefix)
    
    async def get_kb_file_metadata(self, s3_key: str) -> dict[str, Any]:
        """
        Get metadata for a KB file.
        
        Args:
            s3_key: S3 key of the file
            
        Returns:
            File metadata including etag, size, last_modified
        """
        return await self.get_file_metadata(s3_key)


# Singleton instance - will be registered in service registry
s3_service = None


def get_s3_service() -> S3Service:
    """Get the singleton S3 service instance."""
    global s3_service
    if s3_service is None:
        s3_service = S3Service()
    return s3_service
