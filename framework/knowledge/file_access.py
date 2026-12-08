"""Exact managed-file read boundaries shared by catalog samples and retrieval."""

import re

# The denied-id expression is interpolated into SQL, so it must be a positional asyncpg placeholder cast to text[].
_DENIED_PARAM_PATTERN = re.compile(r"\$[1-9][0-9]*::text\[\]")


def managed_file_read_predicate(denied_param: str) -> str:
    """Accept a caller-owned bound SQL expression, never user-supplied SQL."""
    if not _DENIED_PARAM_PATTERN.fullmatch(denied_param):
        raise ValueError(f"Denied-id parameter must be a $N::text[] placeholder, got {denied_param!r}")
    return " AND ".join(
        [
            f"document_id <> ALL({denied_param})",
            f"source_file <> ALL({denied_param})",
            *[
                f"COALESCE(chunk_metadata->>'{field}', '') <> ALL({denied_param})"
                for field in ("filename", "original_filename", "file_name")
            ],
            f"(kb_id::text || '/' || document_id) <> ALL({denied_param})",
            "NOT EXISTS (SELECT 1 FROM kb_source_files AS denied_source "  # noqa: S608  # QRY-5[bind-placeholder]: denied_param is validated as a $N::text[] placeholder above
            "WHERE denied_source.kb_id = kb_documents.kb_id "
            "AND denied_source.document_id = kb_documents.document_id "
            f"AND denied_source.original_filename = ANY({denied_param}))",
        ]
    )
