from framework.knowledge.vectordb.pgvector_db import PGVectorDB


def test_pgvector_row_metadata_uses_authoritative_source_object_key() -> None:
    source_key = "knowledge_bases/2e7d8f64-2f04-4f3e-9f76-8a7ce642f819/source.txt"
    metadata = PGVectorDB._parse_row_metadata(
        {
            "chunk_metadata": {"s3_key": "stale/source.txt"},
            "document_id": "75dc3f47d2f34c5aa052867bd56f8611",
            "chunk_index": 0,
            "source_file": "source.txt",
            "s3_key": source_key,
        }
    )

    assert metadata["s3_key"] == source_key


def test_pgvector_row_metadata_clears_stale_source_object_key() -> None:
    metadata = PGVectorDB._parse_row_metadata(
        {
            "chunk_metadata": {"s3_key": "stale/source.txt"},
            "document_id": "75dc3f47d2f34c5aa052867bd56f8611",
            "chunk_index": 0,
            "source_file": "source.txt",
            "s3_key": None,
        }
    )

    assert "s3_key" not in metadata


def test_pgvector_row_metadata_flattens_custom_without_mutating_the_row() -> None:
    row = {"chunk_metadata": {"custom": {"team": "platform"}}}

    metadata = PGVectorDB._parse_row_metadata(row)

    assert metadata == {"team": "platform"}
    assert row["chunk_metadata"] == {"custom": {"team": "platform"}}


def test_pgvector_row_metadata_preserves_non_mapping_custom_values() -> None:
    metadata = PGVectorDB._parse_row_metadata({"chunk_metadata": {"custom": "legacy"}})

    assert metadata == {"custom": "legacy"}
