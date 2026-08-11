"""
File utilities for knowledge base operations.

Extracted from KnowledgeBaseService to follow .cursorrules principle of
simplicity over extensibility - removing unnecessary service layer abstraction.
"""

import contextlib
from datetime import datetime, timezone
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any
import uuid
import zipfile

from fastapi import HTTPException, UploadFile

from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

# File management configuration
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB per file
MAX_TOTAL_SIZE = 500 * 1024 * 1024  # 500MB total per KB
MAX_ZIP_ENTRIES = 1000
MAX_ZIP_COMPRESSION_RATIO = 100
INVALID_ZIP_ARCHIVE_DETAIL = "Invalid zip archive"
SUPPORTED_FILE_TYPES = {
    # Text formats
    ".txt",
    ".md",
    ".markdown",
    ".rtf",
    # Office documents
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".xls",
    # Web content
    ".html",
    ".htm",
    ".xml",
    # Data formats
    ".csv",
    ".tsv",
    ".json",
    # Other formats
    ".epub",
    ".msg",
    ".eml",
    # Image files with vision analysis support
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
}
_SAFE_UPLOAD_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ZipExtractionError(Exception):
    """Archive validation failed before or during safe extraction."""

    def __init__(self, detail: str, *, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _validate_zip_member_path(member_name: str) -> PurePosixPath:
    """Return a normalized zip member path or raise for unsafe archive entries."""
    normalized = member_name.replace("\\", "/")
    member_path = PurePosixPath(normalized)
    parts = member_path.parts

    if not parts or member_path.is_absolute():
        raise ZipExtractionError(f"Unsafe zip entry path: {member_name}")
    if any(part in ("", ".", "..") for part in parts):
        raise ZipExtractionError(f"Unsafe zip entry path: {member_name}")
    if ":" in parts[0]:
        raise ZipExtractionError(f"Unsafe zip entry path: {member_name}")

    return member_path


def safe_upload_filename(filename: str | None) -> str:
    """Return a single path-safe filename segment for user supplied upload names."""
    basename = Path(filename or "upload").name
    sanitized = _SAFE_UPLOAD_FILENAME_RE.sub("_", basename).strip("._")
    return sanitized or "upload"


def resolve_path_under_root(root: Path, *path_parts: str, detail: str = "Path cannot escape root") -> Path:
    """Resolve a descendant path using real paths and enforce root containment."""
    root_path = os.path.realpath(root)
    candidate_path = os.path.realpath(os.path.join(root_path, *path_parts))
    try:
        is_contained = os.path.commonpath([root_path, candidate_path]) == root_path
    except ValueError:
        is_contained = False
    if not is_contained:
        raise HTTPException(status_code=400, detail=detail)
    return Path(candidate_path)


def resolve_kb_upload_dir(kb_name: str) -> Path:
    """Resolve a KB upload directory and keep it under the configured upload root."""
    upload_root = Path("uploads/knowledge_bases").resolve()
    return resolve_path_under_root(upload_root, kb_name, detail="KB name cannot escape upload root")


def safe_extract_zip(
    zip_path: str | os.PathLike[str],
    extract_dir: str | os.PathLike[str],
    *,
    allowed_extensions: set[str] | None = None,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_total_size: int = MAX_TOTAL_SIZE,
    max_file_size: int = MAX_FILE_SIZE,
    max_compression_ratio: float = MAX_ZIP_COMPRESSION_RATIO,
) -> list[Path]:
    """Safely extract a zip archive and return extracted files.

    This rejects path traversal, absolute paths, symlinks, and archive bombs before
    writing files to disk. Unsupported extensions are skipped after path safety is
    verified, matching the KB upload UX where mixed zip archives are allowed.
    """
    root = Path(extract_dir)
    root.mkdir(parents=True, exist_ok=True)
    root_resolved = root.resolve()
    extracted: list[Path] = []
    total_size = 0
    written_total_size = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            members = archive.infolist()
            if len(members) > max_entries:
                raise ZipExtractionError(
                    f"Zip archive contains more than {max_entries} entries",
                    status_code=413,
                )

            for info in members:
                member_path = _validate_zip_member_path(info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ZipExtractionError(f"Zip archive contains unsupported symlink: {info.filename}")
                if info.is_dir():
                    continue

                target_path = (root / Path(*member_path.parts)).resolve()
                try:
                    target_path.relative_to(root_resolved)
                except ValueError as e:
                    raise ZipExtractionError(f"Unsafe zip entry path: {info.filename}") from e

                if allowed_extensions is not None and target_path.suffix.lower() not in allowed_extensions:
                    continue

                if info.file_size > 0 and info.compress_size == 0:
                    raise ZipExtractionError(f"Zip entry '{info.filename}' has invalid compressed size")
                if (
                    info.compress_size > 0
                    and max_compression_ratio > 0
                    and info.file_size / info.compress_size > max_compression_ratio
                ):
                    raise ZipExtractionError(
                        f"Zip entry '{info.filename}' exceeds the compression ratio limit",
                        status_code=413,
                    )
                if info.file_size > max_file_size:
                    raise ZipExtractionError(
                        f"Zip entry '{info.filename}' exceeds the {max_file_size // (1024 * 1024)}MB file limit",
                        status_code=413,
                    )

                total_size += info.file_size
                if total_size > max_total_size:
                    raise ZipExtractionError(
                        f"Zip archive exceeds the {max_total_size // (1024 * 1024)}MB total size limit",
                        status_code=413,
                    )

                target_path.parent.mkdir(parents=True, exist_ok=True)
                bytes_written = 0
                try:
                    with archive.open(info, "r") as src, open(target_path, "wb") as dst:
                        while chunk := src.read(1024 * 1024):
                            bytes_written += len(chunk)
                            written_total_size += len(chunk)
                            if bytes_written > max_file_size:
                                raise ZipExtractionError(
                                    f"Zip entry '{info.filename}' exceeds the "
                                    f"{max_file_size // (1024 * 1024)}MB file limit",
                                    status_code=413,
                                )
                            if written_total_size > max_total_size:
                                raise ZipExtractionError(
                                    f"Zip archive exceeds the {max_total_size // (1024 * 1024)}MB total size limit",
                                    status_code=413,
                                )
                            dst.write(chunk)
                    if bytes_written != info.file_size:
                        raise ZipExtractionError(f"Zip entry '{info.filename}' size mismatch")
                except Exception:
                    with contextlib.suppress(OSError):
                        target_path.unlink()
                    raise
                extracted.append(target_path)
    except zipfile.BadZipFile as e:
        raise ZipExtractionError(INVALID_ZIP_ARCHIVE_DETAIL) from e

    return extracted


async def get_file_metadata(file_path: str) -> dict[str, Any]:
    """Get metadata for a specific file."""
    try:
        path = Path(file_path)
        if path.exists():
            stat = path.stat()

            result = {
                "filename": path.name,
                "filepath": str(path),
                "size_bytes": stat.st_size,
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "file_type": path.suffix.lstrip(".") or "unknown",
                "last_modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                "processing_status": "processed",
            }
            return result
        else:
            # File doesn't exist at the expected path
            result = {
                "filename": Path(file_path).name,
                "filepath": file_path,
                "size_bytes": 0,
                "size_mb": 0.0,
                "file_type": Path(file_path).suffix.lstrip(".") or "unknown",
                "last_modified": datetime.now(timezone.utc).isoformat(),
                "processing_status": "missing",
            }
            return result
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Error getting metadata for file '{file_path}': {e}")
        return {
            "filename": Path(file_path).name,
            "filepath": file_path,
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "unknown",
            "last_modified": datetime.now(timezone.utc).isoformat(),
            "processing_status": "error",
            "error": str(e),
        }


async def validate_uploaded_files(files: list[UploadFile]) -> None:
    """Comprehensive file validation with security checks."""
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    total_size = 0

    for file in files:
        # Validate individual file
        file_validation = await validate_single_file(file)
        total_size += file_validation["size"]

    # Check total size limit
    if total_size > MAX_TOTAL_SIZE:
        size_mb = total_size / (1024 * 1024)
        limit_mb = MAX_TOTAL_SIZE / (1024 * 1024)
        raise HTTPException(
            status_code=413,
            detail=f"Total file size ({size_mb:.1f}MB) exceeds limit ({limit_mb:.1f}MB)",
        )

    logger.info(f"Validated {len(files)} files, total size: {total_size / (1024 * 1024):.1f}MB")


async def validate_single_file(file: UploadFile) -> dict[str, Any]:
    """Validate a single uploaded file."""
    # Check file size
    file_content = await file.read()
    file_size = len(file_content)
    await file.seek(0)  # Reset file pointer

    if file_size > MAX_FILE_SIZE:
        size_mb = file_size / (1024 * 1024)
        limit_mb = MAX_FILE_SIZE / (1024 * 1024)
        raise HTTPException(
            status_code=413,
            detail=f"File '{file.filename}' ({size_mb:.1f}MB) exceeds size limit ({limit_mb:.1f}MB)",
        )

    # Validate filename
    if not file.filename or file.filename.strip() == "":
        raise HTTPException(status_code=400, detail="File must have a valid filename")

    # Check for dangerous filenames
    dangerous_patterns = ["..", "/", "\\", ":", "*", "?", '"', "<", ">", "|"]
    if any(pattern in file.filename for pattern in dangerous_patterns):
        raise HTTPException(
            status_code=400,
            detail=f"Filename '{file.filename}' contains invalid characters",
        )

    # Validate file extension
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in SUPPORTED_FILE_TYPES:
        supported = ", ".join(sorted(SUPPORTED_FILE_TYPES))
        raise HTTPException(
            status_code=415,
            detail=f"File type '{file_ext}' not supported. Supported types: {supported}",
        )

    return {
        "filename": file.filename,
        "size": file_size,
        "type": file_ext,
        "mime_type": file.content_type,
        "validation_status": "passed",
    }


async def save_uploaded_file(file: UploadFile, kb_dir: Path) -> Path:
    """Save an uploaded file to the KB directory."""
    # Generate unique filename to avoid conflicts
    file_id = uuid.uuid4().hex[:8]
    filename = f"{file_id}_{safe_upload_filename(file.filename)}"
    file_path = resolve_path_under_root(kb_dir, filename, detail="Upload filename cannot escape KB directory")

    # Save file
    content = await file.read()
    with open(file_path, "wb") as f:
        f.write(content)

    logger.debug(f"Saved uploaded file: {file_path}")
    return file_path


async def save_uploaded_files(files: list[UploadFile], kb_name: str) -> list[str]:
    """Stage uploaded files locally and return their paths.

    The KB lifecycle that consumes these paths owns durable S3 persistence.
    Uploading here would create a second, name-keyed object before indexing has
    accepted the source and leave no exact object identity for compensation.
    """
    # Create directory for this KB
    kb_dir = resolve_kb_upload_dir(kb_name)
    kb_dir.mkdir(parents=True, exist_ok=True)

    saved_files = []

    for file in files:
        file_path = await save_uploaded_file(file, kb_dir)
        saved_files.append(str(file_path))

    return saved_files


async def save_temp_file(content: bytes, suffix: str = "", prefix: str = "kb_") -> str:
    """Create and save a temporary file, returning its path.
    This helper is used by tests that expect a function to materialize temp files.
    """
    import tempfile

    for label, value in (("suffix", suffix), ("prefix", prefix)):
        if Path(value).name != value or any(separator in value for separator in ("/", "\\")):
            raise ValueError(f"Temporary file {label} must be a single path segment")

    fd, path = tempfile.mkstemp(suffix=suffix, prefix=prefix)
    os.close(fd)

    def _write() -> None:
        Path(path).write_bytes(content)

    try:
        await run_with_timeout(
            _write,
            timeout_type="file_operations",
            wrap_errors=False,
        )
    except BaseException:
        # A timed-out worker may still hold its own file handle, but the caller
        # owns no descriptor and unlinking prevents a partial temp-file leak.
        with contextlib.suppress(OSError):
            Path(path).unlink()
        raise
    return path


def determine_source_type(file_paths: list[str]) -> str:
    """Determine the appropriate source type based on file extensions."""
    source_types = {
        {
            ".pdf": "pdf",
            ".docx": "docx",
            ".pptx": "powerpoint",
            ".xlsx": "excel",
            ".xls": "excel",
        }.get(Path(path).suffix.lower(), "file")
        for path in file_paths
    }
    return source_types.pop() if len(source_types) == 1 else "file"


async def cleanup_kb_data(kb_name: str) -> None:
    """Clean up all data associated with a knowledge base."""
    try:
        # Remove uploaded files directory
        kb_dir = resolve_kb_upload_dir(kb_name)
        if kb_dir.exists():
            import shutil

            shutil.rmtree(kb_dir)

        # Clean up S3 files if tenant context available
        tenant = get_current_tenant()
        if tenant:
            try:
                s3_service = get_s3_service(tenant)
                prefix = f"knowledge_bases/{kb_name}/"

                # List and delete all files with this prefix
                files = await s3_service.list_files(prefix=prefix)
                for file_info in files:
                    await s3_service.delete_file(file_info["key"])

                logger.info(f"Cleaned up {len(files)} S3 files for KB '{kb_name}'")
            except (ValueError, TypeError, RuntimeError) as e:
                logger.warning(f"Error cleaning up S3 files for KB '{kb_name}': {e}")

        logger.debug(f"Cleaned up data for KB '{kb_name}'")

    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Error cleaning up data for KB '{kb_name}': {e}")
