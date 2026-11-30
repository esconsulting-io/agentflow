"""Inspect Office package metadata before a parser expands its contents."""

import zipfile

MAX_EXPANDED_PACKAGE_BYTES = 256 * 1024 * 1024


class OfficePackageError(ValueError):
    """An Office package exceeds the extraction budget or has an ambiguous directory."""


def validate_package_directory(
    package: zipfile.ZipFile, *, max_bytes: int, format_name: str = "Office"
) -> list[zipfile.ZipInfo]:
    entries = package.infolist()
    if sum(info.file_size for info in entries) > max_bytes:
        raise OfficePackageError(f"{format_name} expanded package exceeds the extraction limit")
    if len({info.filename for info in entries}) != len(entries):
        raise OfficePackageError(f"{format_name} contains duplicate package entries. Upload a valid copy.")
    return entries


def validate_office_file(file_path: str, *, max_bytes: int = MAX_EXPANDED_PACKAGE_BYTES) -> None:
    """Validate OOXML input; legacy binary XLS files have a different parser and no ZIP directory."""
    if file_path.lower().endswith((".docx", ".xlsx", ".pptx")):
        with zipfile.ZipFile(file_path) as package:
            validate_package_directory(package, max_bytes=max_bytes)
