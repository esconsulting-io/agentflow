"""Stable digests for text revisions."""

import hashlib


def source_text_sha256(text: str) -> str:
    """Hash a large extraction without allocating a second complete UTF-8 copy."""
    digest = hashlib.sha256()
    for offset in range(0, len(text), 65_536):
        digest.update(text[offset : offset + 65_536].encode("utf-8"))
    return digest.hexdigest()
