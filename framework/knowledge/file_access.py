"""Exact managed-file read boundaries shared by catalog samples and retrieval."""


def managed_file_read_predicate(denied_param: str, *, include_source_inventory: bool) -> str:
    """Accept a caller-owned bound SQL expression, never user-supplied SQL."""
    predicates = [
        f"COALESCE(document_id, chunk_metadata->>'document_id', '') <> ALL({denied_param})",
        f"COALESCE(source_file, chunk_metadata->>'source_file', '') <> ALL({denied_param})",
        *[
            f"COALESCE(chunk_metadata->>'{field}', '') <> ALL({denied_param})"
            for field in ("filename", "original_filename", "file_name")
        ],
    ]
    if include_source_inventory:
        predicates.extend(
            [
                "(kb_id::text || '/' || COALESCE(document_id, chunk_metadata->>'document_id', '')) "
                f"<> ALL({denied_param})",
                "NOT EXISTS (SELECT 1 FROM kb_source_files AS denied_source "
                "WHERE denied_source.kb_id = kb_documents.kb_id "
                "AND denied_source.document_id = kb_documents.document_id "
                f"AND denied_source.original_filename = ANY({denied_param}))",
            ]
        )
    return " AND ".join(predicates)
