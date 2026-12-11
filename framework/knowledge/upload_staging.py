"""Knowledge-base upload staging: upload validation, tenant/KB staging paths,
safe zip extraction, temp files, and local upload cleanup."""

import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
from typing import Any
import uuid
import zipfile

from fastapi import UploadFile

from framework.database.connection import validate_tenant_name
from framework.knowledge.utils import get_document_type_from_extension
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

# File management configuration
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB per file
MAX_TOTAL_SIZE = 500 * 1024 * 1024  # 500MB total per KB
MAX_ZIP_ENTRIES = 1000
MAX_ZIP_COMPRESSION_RATIO = 100
INVALID_ZIP_ARCHIVE_DETAIL = "Invalid zip archive"
# Client copy for a ZipExtractionError by its status; the per-entry reason is logged.
ARCHIVE_TOO_LARGE_DETAIL = (
    "The archive exceeds the upload limits: too many entries, a file or the total size is too large, "
    "or a file is compressed too heavily."
)
ARCHIVE_ENTRY_INVALID_DETAIL = (
    "The archive contains an entry that cannot be extracted safely: an unsafe path, a symlink or a corrupted file."
)
SUPPORTED_FILE_TYPES = {
    # Text formats
    ".txt",
    ".md",
    ".markdown",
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
    ".eml",
}
_SAFE_UPLOAD_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class UploadValidationError(Exception):
    """An upload or staging path was rejected; ``status_code`` is the HTTP status it maps to."""

    def __init__(self, detail: str, *, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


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


def _safe_upload_filename(filename: str | None) -> str:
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
        raise UploadValidationError(detail)
    return Path(candidate_path)


def _kb_upload_root() -> Path:
    """Return the KB upload root, resolved against the current working directory."""
    return Path("uploads/knowledge_bases").resolve()


def resolve_kb_upload_dir(*, tenant: str, kb_id: str) -> Path:
    """Resolve an immutable tenant/KB staging directory under the upload root."""
    tenant_partition = kb_upload_tenant_partition(tenant)
    try:
        canonical_kb_id = str(uuid.UUID(kb_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("KB upload staging requires a canonical UUID") from exc
    if canonical_kb_id != kb_id:
        raise ValueError("KB upload staging requires a canonical UUID")
    return resolve_path_under_root(
        _kb_upload_root(),
        tenant_partition,
        canonical_kb_id,
        detail="KB upload identity cannot escape upload root",
    )


def kb_upload_tenant_partition(tenant: str) -> str:
    """Return the stable non-reversible directory partition for a tenant."""
    normalized_tenant = validate_tenant_name(tenant)
    return hashlib.sha256(normalized_tenant.encode()).hexdigest()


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


def get_file_metadata(file_path: str) -> dict[str, Any]:
    """Describe a source path for file listings.

    Paths that don't exist locally (deleted staged files, URL sources on legacy
    website KBs) are reported with ``processing_status: "missing"`` so the file
    still appears in listings instead of silently dropping out.
    """
    path = Path(file_path)
    if not path.exists():
        return {
            "filename": path.name,
            "filepath": file_path,
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": path.suffix.lstrip(".") or "unknown",
            "last_modified": datetime.now(timezone.utc).isoformat(),
            "processing_status": "missing",
        }

    file_stat = path.stat()
    return {
        "filename": path.name,
        "filepath": str(path),
        "size_bytes": file_stat.st_size,
        "size_mb": round(file_stat.st_size / (1024 * 1024), 2),
        "file_type": path.suffix.lstrip(".") or "unknown",
        "last_modified": datetime.fromtimestamp(file_stat.st_mtime, timezone.utc).isoformat(),
        "processing_status": "processed",
    }


async def validate_uploaded_files(files: list[UploadFile]) -> None:
    """Comprehensive file validation with security checks."""
    if not files:
        raise UploadValidationError("No files provided")

    total_size = 0

    for file in files:
        total_size += await validate_single_file(file)

    if total_size > MAX_TOTAL_SIZE:
        size_mb = total_size / (1024 * 1024)
        limit_mb = MAX_TOTAL_SIZE / (1024 * 1024)
        raise UploadValidationError(
            f"Total file size ({size_mb:.1f}MB) exceeds limit ({limit_mb:.1f}MB)",
            status_code=413,
        )


async def validate_single_file(file: UploadFile) -> int:
    """Validate a single uploaded file and return its size in bytes."""
    # Check file size via the underlying seekable file object without buffering the payload
    file.file.seek(0, os.SEEK_END)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size > MAX_FILE_SIZE:
        size_mb = file_size / (1024 * 1024)
        limit_mb = MAX_FILE_SIZE / (1024 * 1024)
        raise UploadValidationError(
            f"File '{file.filename}' ({size_mb:.1f}MB) exceeds size limit ({limit_mb:.1f}MB)",
            status_code=413,
        )

    # Validate filename
    if not file.filename or file.filename.strip() == "":
        raise UploadValidationError("File must have a valid filename")
    if len(file.filename) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in file.filename):
        raise UploadValidationError("Filename must be at most 255 characters and contain no control characters")

    # Check for dangerous filenames
    dangerous_patterns = ["..", "/", "\\", ":", "*", "?", '"', "<", ">", "|"]
    if any(pattern in file.filename for pattern in dangerous_patterns):
        raise UploadValidationError(f"Filename '{file.filename}' contains invalid characters")

    # Validate file extension
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in SUPPORTED_FILE_TYPES:
        supported = ", ".join(sorted(SUPPORTED_FILE_TYPES))
        raise UploadValidationError(
            f"File type '{file_ext}' not supported. Supported types: {supported}",
            status_code=415,
        )

    return file_size


async def _save_uploaded_file(file: UploadFile, kb_dir: Path) -> Path:
    """Save an uploaded file to the KB directory."""
    # Generate unique filename to avoid conflicts
    file_id = uuid.uuid4().hex[:8]
    safe_name = _safe_upload_filename(file.filename)
    suffix = Path(safe_name).suffix
    # The randomized prefix shares the filesystem's 255-byte component limit.
    # Original display names are retained separately by source custody.
    filename = f"{file_id}_{Path(safe_name).stem[: 246 - len(suffix)]}{suffix}"
    file_path = resolve_path_under_root(kb_dir, filename, detail="Upload filename cannot escape KB directory")

    def _copy() -> None:
        # Stream to disk without buffering the whole upload in memory
        file.file.seek(0)
        with open(file_path, "xb") as f:
            try:
                shutil.copyfileobj(file.file, f, length=1024 * 1024)
            except BaseException:
                file_path.unlink(missing_ok=True)
                raise

    # No timeout: a timeout cannot stop the copying thread, and callers validate the upload
    # against MAX_FILE_SIZE first. A cancelled caller waits for the copy to exit, so the
    # thread cannot recreate the file after the unlink below.
    try:
        await await_cancellation_safe(asyncio.to_thread(_copy))
    except asyncio.CancelledError:
        file_path.unlink(missing_ok=True)
        raise

    logger.debug(f"Saved uploaded file: {file_path}")
    return file_path


async def save_uploaded_files(files: list[UploadFile], *, tenant: str, kb_id: str) -> list[str]:
    """Stage uploaded files locally and return their paths.

    The KB lifecycle that consumes these paths owns durable S3 persistence.
    Uploading here would create a second object before indexing has
    accepted the source and leave no exact object identity for compensation.
    """
    # Create directory for this KB
    kb_dir = resolve_kb_upload_dir(tenant=tenant, kb_id=kb_id)
    kb_dir.mkdir(parents=True, exist_ok=True)

    saved_files = []

    try:
        for file in files:
            file_path = await _save_uploaded_file(file, kb_dir)
            saved_files.append(str(file_path))
    except BaseException:
        for saved_path in saved_files:
            Path(saved_path).unlink(missing_ok=True)  # noqa: ASYNC240  # ASYNC-1[cancellation-cleanup]: unlink each saved_path synchronously so a re-cancel cannot leak partial uploads
        raise

    return saved_files


async def save_temp_file(content: bytes, suffix: str = "", prefix: str = "kb_") -> str:
    """Write ``content`` to a fresh temp file and return its path; the caller owns deletion.

    ``suffix`` may derive from user-supplied filenames, so both parts are
    rejected unless they are a single path segment.
    """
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
            Path(path).unlink()  # noqa: ASYNC240  # ASYNC-1[cancellation-cleanup]: unlink the timed-out temp path synchronously so a re-cancel cannot leak it
        raise
    return path


# Document types that also name a KB source type when every file in the KB has that type.
_SINGLE_TYPE_KB_SOURCE_TYPES = frozenset({"pdf", "docx", "powerpoint", "excel"})


def determine_source_type(file_paths: list[str]) -> str:
    """Return the source type shared by every file, or "file" for mixed or generic content."""
    document_types = {get_document_type_from_extension(path) for path in file_paths}
    if len(document_types) == 1 and (document_type := document_types.pop()) in _SINGLE_TYPE_KB_SOURCE_TYPES:
        return document_type
    return "file"


async def cleanup_kb_data(*, tenant: str, kb_id: str) -> None:
    """Remove the KB's local upload directory. S3 objects are ID-keyed and owned by the KB delete lifecycle."""
    kb_dir = resolve_kb_upload_dir(tenant=tenant, kb_id=kb_id)
    if kb_dir.exists():
        await await_cancellation_safe(asyncio.to_thread(shutil.rmtree, kb_dir))
    logger.debug(f"Cleaned up upload directory for KB '{kb_id}'")


def cleanup_legacy_kb_source_paths(*, kb_name: str, source_paths: list[str]) -> bool:
    """Remove only tracked files from the shared legacy name-keyed directory."""
    try:
        legacy_dir = resolve_path_under_root(_kb_upload_root(), kb_name, detail="KB name cannot escape upload root")
    except UploadValidationError:
        # The legacy writer used the same containment check, so no owned
        # name-keyed directory could have been created for this name.
        return True
    verified = True
    tracked_legacy_path = False
    for raw_path in source_paths:
        if not isinstance(raw_path, str) or raw_path.startswith(("http://", "https://", "s3://")):
            continue
        candidate = Path(raw_path).expanduser().resolve(strict=False)
        try:
            if not candidate.is_relative_to(legacy_dir):
                continue
        except ValueError:
            continue
        tracked_legacy_path = True
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            verified = False
        if candidate.exists():
            verified = False
    if tracked_legacy_path and legacy_dir.exists():
        # The remaining untracked entries may belong to a same-name KB in
        # another tenant; never delete the shared directory recursively.
        with contextlib.suppress(OSError):
            legacy_dir.rmdir()
    return verified and (not tracked_legacy_path or not legacy_dir.exists())
