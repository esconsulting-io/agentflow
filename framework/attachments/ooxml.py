"""Public Office-package admission helpers."""

from framework.document_parsing.office_package import (
    MAX_EXPANDED_PACKAGE_BYTES as MAX_EXPANDED_PACKAGE_BYTES,
    OfficePackageError as OfficePackageError,
    validate_office_file as _validate_office_file,
    validate_package_directory as validate_package_directory,
)


def validate_office_file(file_path: str) -> None:
    _validate_office_file(file_path, max_bytes=MAX_EXPANDED_PACKAGE_BYTES)
