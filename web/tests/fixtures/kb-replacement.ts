// Fictitious actual Core source/receipt/batch models and batch get_results producer output.
export function kbReplacementWire(){return {
  "inventory": {
    "kb_id": "11111111-1111-4111-8111-111111111111",
    "sources": [
      {
        "document_id": "33333333-3333-4333-8333-333333333333",
        "original_filename": "Fictitious original.txt",
        "media_type": "text/plain",
        "size_bytes": 18,
        "state": "indexed",
        "generation": "44444444-4444-4444-8444-444444444444",
        "published_generation": "44444444-4444-4444-8444-444444444444",
        "chunk_count": 2,
        "created_at": "2026-11-19T15:00:00.123456Z",
        "updated_at": "2026-11-19T15:00:00.123456Z"
      }
    ],
    "total_count": 1,
    "processing_count": 0,
    "has_more": false,
    "next_cursor": null
  },
  "replacement": {
    "document_id": "33333333-3333-4333-8333-333333333333",
    "generation": "44444444-4444-4444-8444-444444444444"
  },
  "receipt": {
    "kb_id": "11111111-1111-4111-8111-111111111111",
    "job_id": "77777777-7777-4777-8777-777777777777",
    "files_queued": 1,
    "status": "queued"
  },
  "batch": {
    "id": "77777777-7777-4777-8777-777777777777",
    "status": "completed",
    "progress": {
      "processed": 1,
      "total": 1,
      "percent": 100
    },
    "created_by_user_id": "fictitious-user",
    "created_at": "2026-11-19T15:00:00.123456+00:00",
    "started_at": "2026-11-19T15:00:00.123456+00:00",
    "completed_at": "2026-11-19T15:00:00.123456+00:00",
    "error": null,
    "failed_items": 0,
    "empty_items": 0,
    "indexed_items": 1,
    "metadata": {
      "operation": "kb_ingest",
      "config": {
        "kb_id": "11111111-1111-4111-8111-111111111111"
      },
      "tenant_id": "fictitious-tenant"
    }
  },
  "output": {
    "id": "77777777-7777-4777-8777-777777777777",
    "status": "completed",
    "offset": 0,
    "limit": 10,
    "total": 1,
    "has_more": false,
    "next_offset": null,
    "results": [
      {
        "index": 0,
        "input": {
          "source_version": {
            "document_id": "55555555-5555-4555-8555-555555555555",
            "generation": "66666666-6666-4666-8666-666666666666"
          }
        },
        "status": "completed",
        "result": {
          "status": "added",
          "document_id": "55555555-5555-4555-8555-555555555555",
          "file_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "chunk_count": 2,
          "s3_key": "fictitious-object-key"
        },
        "error": null,
        "processed_at": "2026-11-19T15:00:00.123456+00:00"
      }
    ]
  },
  "published": {
    "kb_id": "11111111-1111-4111-8111-111111111111",
    "sources": [
      {
        "document_id": "55555555-5555-4555-8555-555555555555",
        "original_filename": "Fictitious replacement.txt",
        "media_type": "text/plain",
        "size_bytes": 18,
        "state": "indexed",
        "generation": "66666666-6666-4666-8666-666666666666",
        "published_generation": "66666666-6666-4666-8666-666666666666",
        "chunk_count": 2,
        "created_at": "2026-11-19T15:00:00.123456Z",
        "updated_at": "2026-11-19T15:00:00.123456Z"
      }
    ],
    "total_count": 1,
    "processing_count": 0,
    "has_more": false,
    "next_cursor": null
  }
};}
