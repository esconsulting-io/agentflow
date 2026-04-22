# KB Correctness & Durability Audit — Phase 2

**Date:** 2026-04-22  
**Scope:** Ingestion transactions, embedding dimension tracking, chunk dedup, retry semantics, cache invalidation, multi-vector edge cases, search determinism, tenancy  
**Phase 1 findings:** Hybrid search ✓, Cohere reranking ✓, contextual retrieval ✓, multi-vector ✓; gaps: chunk dedup on reprocess, 1536 hardcoded with no validation, silent model-swap corruption.

---

## 1. Findings Table

| Category | Issue | Severity | File:Line | Impact |
|----------|-------|----------|-----------|--------|
| **Embedding Dimension** | `DEFAULT_EMBEDDING_DIMENSION = 1536` hardcoded; no storage in KB config or database | High | `constants.py:32`, `knowledge_base.py:305` | Embedding model swap silently produces wrong-dim vectors → silent search corruption |
| **Embedding Dimension** | `embedding_dim` passed to PGVectorDB but never persisted; next KB load uses embedder's inferred dim | High | `pgvector_db.py:95`, `knowledge_base.py:308` | KB load with different model auto-infers dim; no validation mismatch detected |
| **Chunk Dedup on Reprocess** | No unique constraint on `(kb_id, source_file, chunking_strategy)` tuple | High | `pgvector_db.py:186-205` (schema) | Re-ingesting same file with new chunking strategy creates duplicate chunks; no dedup |
| **Chunk Dedup on Reprocess** | Ingestion computes `document_uuid` from `(kb_id, source_filename)` + UUIDv5, not chunking strategy | High | `knowledge_base.py:627`, `pgvector_db.py:527` | Different chunking on same file → same `document_uuid` → ON CONFLICT overwrites only matching IDs, old chunks remain |
| **Ingestion Transaction Boundaries** | `add_document_chunks()` spans multiple `executemany()` calls (main insert, title, field embeddings) with no transaction wrapper | Medium | `pgvector_db.py:587–636` | Embedding failure mid-batch leaves partial chunks indexed; no rollback |
| **Retry Semantics** | LiteLLM embedding calls have no retry loop; single timeout propagates as RuntimeError to caller | Medium | `litellm_embedder.py:225`, `knowledge_base.py:559` | Transient API failure (e.g., 429, connection drop) fails entire KB ingestion; no exponential backoff |
| **Cache Invalidation** | KB registry (`kb_registry.py`) has no `unregister()` trigger when KB config mutates | Medium | `kb_registry.py:70–74` | User updates chunking strategy via API; in-memory KB still uses old config until process restart |
| **Cache Invalidation** | PGVector pool cached by DSN; no flush when KB's embedding dimension changes | Medium | `pgvector_db.py:144–147` | New KB loaded with different dim; old pool reused → INSERT uses wrong VECTOR column type |
| **Multi-Vector Edge Case** | `multi_vector_fields` accepts arbitrary strings (e.g., "custom_field") without validation | Low | `knowledge_base.py:570–574` | "custom_field" passed to embedder; embeddings collected but field never wired in search (silently unused) |
| **Multi-Vector Edge Case** | Search filters to configured fields only; non-existent field embeddings silently skipped | Low | `pgvector_db.py:476–487` | KB config lists "custom_field" in `multi_vector_fields`; embeddings stored but never queried |
| **Search Result Determinism** | RRF fusion uses doc ID as tiebreaker; ID format is `kb_id:document_uuid:chunk_index` (deterministic) | Low | `result_fusion.py:190`, `pgvector_db.py:934–935` | Identical query + corpus should return same top-k; tiebreaker ensures ordering stability ✓ |
| **Tenancy on Ingestion Path** | Every DB insert, S3 write, embed call inherits `get_current_tenant()` correctly | Low | `pgvector_db.py:65–74`, `knowledge_base.py:689–695` | Tenant context verified inline; leakage risk is low ✓ |

---

## 2. Detailed Analysis

### 2.1 Ingestion Transaction Boundaries (Issue #1)

**File:** `framework/knowledge/vectordb/pgvector_db.py:490–636` (`add_document_chunks`)

The ingestion flow inserts chunks in multiple `executemany()` calls:

1. **Main insert** (line 587–602): id, kb_id, document_id, content, chunk_metadata, embedding
2. **Title embeddings** (line 604–621): UPDATE title_embedding column
3. **Field embeddings** (line 623–636): UPDATE per-field embedding columns

Each call is independent. If embedding provider fails or DB connection drops between call 1 and call 2, the main chunks are committed but title/field embeddings are missing — partial data is permanently stored.

**Proposal:**

Wrap all three executemany calls in a single `conn.transaction()` block:

```python
async with self._pool.acquire() as conn:
    async with conn.transaction():
        # Main insert
        await conn.executemany(INSERT..., records)
        
        # Title embeddings (if any)
        if title_embeddings:
            await conn.executemany(UPDATE..., title_updates)
        
        # Field embeddings (if any)
        if additional_field_embeddings:
            for field, embs in ...:
                await conn.executemany(UPDATE..., field_updates)
```

**Migration:** No schema change; code-only fix.

---

### 2.2 Embedding Dimension Tracking (Issue #2–3)

**Files:**
- `framework/knowledge/constants.py:32` — `DEFAULT_EMBEDDING_DIMENSION = 1536`
- `framework/knowledge/knowledge_base.py:305–313` — `_create_vector_db()`
- `framework/knowledge/embedders/litellm_embedder.py:67` — `_embedding_dim = dimensions or self._default_dimension(model)`
- `framework/knowledge/kb_persistence.py:18–56` — `build_kb_config_dict()` (NO embedding_dim field)

**The Gap:**

1. Embedder dimension is inferred at runtime from model name (e.g., "text-embedding-3-small" → 1536).
2. Column type `VECTOR(1536)` is created at first KB load (`pgvector_db._bootstrap()`).
3. If user swaps embedding model (e.g., to "text-embedding-3-large" → 3072), the KB's config is updated but **no new dimension is stored**.
4. Next KB load calls `get_embedding_dimension()` which re-infers from the **new** model name → 3072.
5. Insert tries to write 3072-dim vector into a 1536-dim column → **silent truncation or error (vendor-dependent)**.

**Why This Matters:**

- OpenAI's API returns 3072-dim vectors for text-embedding-3-large.
- PGVector column is typed `VECTOR(1536)`.
- asyncpg's pgvector codec either silently truncates (wrong semantics) or raises an error that corrupts the batch.

**Minimal Fix:**

1. **Add `embedding_dimension` column to `knowledge_bases` table** (tracks the dim of vectors in kb_documents).
2. **Update `KBConfig` and `build_kb_config_dict()`** to include `embedding_dimension`.
3. **Validate on search**: If inferred dim != stored dim, raise error (don't silently use new dim).
4. **Alembic migration:**

```python
# Migration: 040_add_embedding_dimension_to_kbs.py
def upgrade():
    op.add_column('knowledge_bases', sa.Column(
        'embedding_dimension', sa.Integer(), nullable=True,
        comment='Embedding dimension of vectors in kb_documents'
    ))
    op.create_index('idx_kbs_embedding_dimension', 'knowledge_bases', ['embedding_dimension'])

def downgrade():
    op.drop_index('idx_kbs_embedding_dimension', 'knowledge_bases')
    op.drop_column('knowledge_bases', 'embedding_dimension')
```

5. **KnowledgeBase.save_to_database()** stores `embedding_dimension`:

```python
# In kb_persistence.py
"embedding_dimension": kb.embedder.get_embedding_dimension() if kb._embedder else None,

# In knowledge_base.py::save_to_database()
existing.embedding_dimension = self.embedder.get_embedding_dimension()
```

6. **KnowledgeBase.load_from_database()** validates on search init:

```python
async def search(self, query: str, ...):
    actual_dim = self.embedder.get_embedding_dimension()
    stored_dim = self._embedding_dimension  # loaded from DB
    if stored_dim and actual_dim != stored_dim:
        raise ValueError(
            f"Embedding model mismatch: KB was built with dim={stored_dim}, "
            f"but current model {self.embedder.model} has dim={actual_dim}"
        )
    # Proceed with search
```

---

### 2.3 Chunk Dedup on Reprocess (Issue #4–5)

**Files:**
- `framework/knowledge/knowledge_base.py:587–656` (`build_or_load()` chunking and grouping)
- `framework/knowledge/vectordb/pgvector_db.py:490–602` (`add_document_chunks()`)

**The Problem:**

User uploads `report.pdf` → chunks into 5 pieces with chunking strategy A → inserted with `document_uuid = uuid5(kb_id + "report.pdf")`.

Next week, user re-uploads `report.pdf` with chunking strategy B → chunks into 7 pieces with **same** `document_uuid`.

Ingestion:
1. Compute `document_uuid = uuid5(kb_id + "report.pdf")` (unchanged).
2. Generate canonical IDs: `kb_id:uuid:0`, `kb_id:uuid:1`, ..., `kb_id:uuid:6` (7 new chunks).
3. INSERT with `ON CONFLICT ... DO UPDATE` for each ID.

Result: Old chunks with IDs `kb_id:uuid:5`, `kb_id:uuid:6`, ..., `kb_id:uuid:99` (if original had 100 chunks) are still in the database. Dedup is **incomplete**.

**Root Cause:**

Dedup key should include chunking strategy (or a content hash), not just filename. Currently:

```python
# knowledge_base.py:627
canonical_key = f"{self.id}/{effective_source_file}"  # No chunking strategy!
document_uuid = _uuid.uuid5(_uuid.NAMESPACE_URL, canonical_key).hex
```

**Solution:**

1. **Delete old chunks by hash before insert**, or
2. **Include chunking strategy in the canonical key**, or
3. **Store `source_file_hash` on each chunk and delete by hash match**.

**Cleanest approach: Delete by source_file + document_id before insert**

```python
# In knowledge_base.py::build_or_load(), before add_document_chunks():
for source_file, doc_chunks in doc_groups.items():
    document_id = ...  # Computed as before
    
    # Delete old chunks for this document (handles chunking strategy changes)
    await self.vector_db.delete_document_chunks(document_id)
    
    # Then insert new chunks
    await self.vector_db.add_document_chunks(
        document_id=document_id,
        chunks=doc_chunks,
        ...
    )
```

**Why this works:**

- `delete_document_chunks(document_id)` uses `DELETE FROM ... WHERE kb_id = $1 AND document_id = $2`, which matches all old chunks regardless of their canonical ID format or count.
- Atomic delete-then-insert within the `add_document_chunks()` transaction (see section 2.1) ensures no orphaned chunks.

**Alembic migration:**

No schema change required. The solution is a procedural change to the ingestion flow.

---

### 2.4 Retry Semantics (Issue #6)

**File:** `framework/knowledge/embedders/litellm_embedder.py:151–199` (`embed_documents`)

Current behavior:

```python
try:
    batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]
    batch_results = await semaphore_gather(*[self._embed_batch(b) for b in batches], max_concurrent=5)
    return flatten(batch_results)
except RuntimeError:
    raise  # Budget errors
except Exception as e:
    logger.error(f"LiteLLM embedding failed: {e}")
    raise RuntimeError(...) from e
```

**Issues:**

1. No retry loop. If `_embed_batch()` times out or returns 429 (rate limit), the entire batch fails.
2. No exponential backoff. A transient network hiccup fails the KB ingestion.
3. Budget errors are re-raised (correct); but other errors are not retried.

**Proposal:**

Wrap batch embedding in a simple retry loop:

```python
async def _embed_batch_with_retry(
    self,
    documents: list[str],
    max_retries: int = 3,
    initial_backoff_sec: float = 1.0,
) -> list[list[float]]:
    """Embed with exponential backoff on transient errors."""
    backoff = initial_backoff_sec
    last_error = None
    
    for attempt in range(max_retries):
        try:
            return await self._embed_batch(documents)
        except RuntimeError:
            raise  # Budget errors — don't retry
        except Exception as e:
            last_error = e
            if attempt < max_retries - 1:
                await asyncio.sleep(backoff)
                backoff *= 2  # Exponential backoff: 1s, 2s, 4s
                logger.warning(
                    f"Embedding batch attempt {attempt + 1} failed: {e}. "
                    f"Retrying in {backoff}s..."
                )
                continue
            else:
                logger.error(f"Embedding batch failed after {max_retries} attempts")
                raise RuntimeError(f"Failed to embed batch after {max_retries} retries: {last_error}") from last_error
```

Update `embed_documents()` to call `_embed_batch_with_retry()` instead of `_embed_batch()`.

**Config:**

Add to `config/settings.py`:

```python
EMBEDDING_RETRY_MAX_ATTEMPTS = int(os.getenv("EMBEDDING_RETRY_MAX_ATTEMPTS", "3"))
EMBEDDING_RETRY_BACKOFF_SEC = float(os.getenv("EMBEDDING_RETRY_BACKOFF_SEC", "1.0"))
```

Pass to embedder init (optional; defaults to 3 attempts, 1s backoff).

---

### 2.5 Cache Invalidation (Issue #7–8)

**Files:**
- `framework/knowledge/kb_registry.py` — in-memory KB cache
- `framework/knowledge/vectordb/pgvector_db.py:144–147` — shared pool cache

**The Problem:**

When a user updates a KB's config (e.g., chunking strategy) via the API:

1. Config is persisted to database.
2. In-memory KB in the registry is **not updated** or invalidated.
3. Next search uses the stale KB (old chunking strategy).
4. Only after process restart is the new config loaded.

Similarly, the PGVector pool is cached by DSN. If embedding dimension changes and a new KB instance is created, the old pool is reused → new column type doesn't match stored chunks.

**Solution 1: KB Registry Invalidation**

Add an `invalidate()` method to the registry:

```python
# kb_registry.py
def invalidate_kb(kb_id: str) -> None:
    """Invalidate a KB from the registry; next lookup will reload from DB."""
    tenant = _tenant_key()
    kb = _knowledge_bases.get(tenant, {}).pop(kb_id, None)
    if kb:
        logger.info(f"Invalidated KB {kb_id} from cache")
```

Call from KB update endpoints:

```python
# In app/endpoints/knowledge.py (or equivalent)
async def update_kb_config(kb_id: str, new_config: dict):
    # ... persist to DB ...
    
    # Invalidate in-memory cache
    from framework.knowledge.kb_registry import invalidate_kb
    invalidate_kb(kb_id)
    
    return {"status": "updated", "kb_id": kb_id}
```

**Solution 2: Pool Flush on New Embedding Dimension**

In `pgvector_db.py`, check if the embedding dimension mismatches before bootstrap:

```python
async def _ensure_pool(self):
    # (existing pool reuse logic)
    await self._bootstrap()  # This now checks dim
    
async def _bootstrap(self):
    await self._ensure_pool()
    async with self._pool.acquire() as conn:
        # Verify column type matches embedding_dim
        existing_cols = await conn.fetch("""
            SELECT column_name, column_default
            FROM information_schema.columns
            WHERE table_name = $1 AND column_name = 'embedding'
        """, self.table_name)
        
        if existing_cols and self.embedding_dim:
            col_type = existing_cols[0]['column_default']  # Parse for VECTOR(N)
            if "VECTOR" in col_type and self.embedding_dim not in col_type:
                raise ValueError(
                    f"Column type mismatch: table has {col_type} but embedder dim={self.embedding_dim}"
                )
```

This catches mismatch at runtime (prevents silent corruption).

---

### 2.6 Multi-Vector & Contextual Retrieval Edge Cases (Issue #9–10)

**File:** `framework/knowledge/knowledge_base.py:566–574` (multi-vector field embedding)

Current code:

```python
for field in self.multi_vector_fields:
    if field in ("title", "section_title"):
        continue
    values = [d.metadata.get(field, "") for d in final_docs]
    embed_jobs[field] = self.embedder.embed_documents(values)
```

**Issue:**

User passes `multi_vector_fields=["custom_field", "title"]`. Embedder is asked to embed "custom_field" from metadata. If metadata doesn't have "custom_field", it embeds empty strings (→ zero vectors). These embeddings are stored but never used in search (no column `custom_field_embedding` wired in pgvector).

**Why:**

Search only queries fields in `pgvector_db.py:912`:

```python
for field, alpha in local_field_alphas.items():
    if field not in self.additional_vector_fields:
        continue
    col = f"{field}_embedding"
    # Search against this column
```

If field is not in `additional_vector_fields`, the embedding is unused. But in KB init, `multi_vector_fields` and `additional_vector_fields` may diverge.

**Fix:**

Validate `multi_vector_fields` at KB init:

```python
# In KnowledgeBase._init_from_config()
ALLOWED_MULTI_VECTOR_FIELDS = {"title", "section_title", "summary", "description", "context"}

invalid_fields = set(self.multi_vector_fields) - ALLOWED_MULTI_VECTOR_FIELDS
if invalid_fields:
    logger.warning(f"Ignoring unknown multi-vector fields: {invalid_fields}")
    self.multi_vector_fields = [f for f in self.multi_vector_fields if f in ALLOWED_MULTI_VECTOR_FIELDS]
```

Or accept custom fields but require they're populated in metadata *before* chunking. Add a docstring.

---

### 2.7 Search Result Determinism (Issue #11)

**Files:**
- `framework/knowledge/mixins/result_fusion.py:189–191` — RRF sort
- `framework/knowledge/vectordb/pgvector_db.py:934–935` — semantic search sort

RRF sort (line 190):

```python
fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
```

Semantic search sort (line 935):

```python
sql += "ORDER BY similarity DESC NULLS LAST, id ASC LIMIT ..."
```

**Conclusion:**

Both use `id ASC` as tiebreaker. Chunk IDs are deterministic (`kb_id:document_uuid:chunk_index`), so identical query + corpus returns identical top-k. ✓

---

### 2.8 Tenancy on Ingestion Path (Issue #12)

**Files:**
- `framework/knowledge/vectordb/pgvector_db.py:65–74` — DSN from tenant context
- `framework/knowledge/knowledge_base.py:689–695` — S3 service from tenant context

**Verification:**

1. **DB:** `PGVectorDB.__init__()` calls `_build_tenant_database_url(tenant)` or uses explicit DSN. Fallback to DATABASE_URL removed (raises error). ✓
2. **S3:** `process_file_incrementally()` calls `get_s3_service(tenant)` where tenant comes from `get_current_tenant()`. ✓
3. **Embedder:** `LiteLLMEmbedder._embed_batch()` resolves tenant API key via `resolve_tenant_api_key(get_tenant_id(), self.model)`. ✓

**Conclusion:**

Tenancy is correctly enforced on ingestion. ✓

---

## 3. Proposed Migration Summary

### 3.1 Alembic Revision: Add `embedding_dimension` Tracking

**File:** `migrations/versions/041_add_embedding_dimension_to_kbs.py`

```python
"""Add embedding_dimension column to knowledge_bases table."""
from alembic import op
import sqlalchemy as sa

def upgrade():
    op.add_column('knowledge_bases', sa.Column(
        'embedding_dimension',
        sa.Integer(),
        nullable=True,
        comment='Vector dimension of embeddings stored for this KB'
    ))
    op.create_index('idx_kbs_embedding_dimension', 'knowledge_bases', ['embedding_dimension'])

def downgrade():
    op.drop_index('idx_kbs_embedding_dimension', 'knowledge_bases')
    op.drop_column('knowledge_bases', 'embedding_dimension')
```

**Changes to code:**

- `KBConfig`: Add `embedding_dimension: int | None = None` field.
- `kb_persistence.build_kb_config_dict()`: Include `embedding_dimension`.
- `KnowledgeBase.save_to_database()`: Store `self.embedder.get_embedding_dimension()`.
- `KnowledgeBase.load_from_database()`: Load stored dim and validate on search.

### 3.2 Chunk Dedup: Delete-Before-Insert

**File:** `framework/knowledge/knowledge_base.py:648`

Before calling `add_document_chunks()`, call:

```python
await self.vector_db.delete_document_chunks(document_id)
```

This deletes all old chunks for the document, then inserts new ones (handles chunking strategy changes).

### 3.3 Ingestion Transactions

**File:** `framework/knowledge/vectordb/pgvector_db.py:587–636`

Wrap all three `executemany()` calls in a single `async with conn.transaction()` block to ensure atomicity.

### 3.4 Retry Semantics

**File:** `framework/knowledge/embedders/litellm_embedder.py`

Add `_embed_batch_with_retry()` method with exponential backoff (3 retries, 1s–4s backoff). Call from `embed_documents()`.

### 3.5 Cache Invalidation

**Files:**
- `framework/knowledge/kb_registry.py`: Add `invalidate_kb(kb_id)` function.
- `app/endpoints/<KB_endpoint>`: Call `invalidate_kb(kb_id)` after config update.

---

## 4. Top-5 Fixes Ranked by Impact

1. **Embedding Dimension Tracking** (High Impact)
   - **Why:** Silent dimension mismatch leads to corrupted embeddings on model swap.
   - **Effort:** Medium (1 migration, 3 code locations).
   - **Recommendation:** Implement immediately (blocks model swap safety).

2. **Chunk Dedup on Reprocess** (High Impact)
   - **Why:** Chunking strategy change leaves orphaned old chunks; queries return duplicates.
   - **Effort:** Low (1-line deletion call; no schema change).
   - **Recommendation:** Implement immediately (quick win).

3. **Ingestion Transaction Boundaries** (Medium Impact)
   - **Why:** Mid-batch embedding failure leaves partial chunks indexed.
   - **Effort:** Low (wrap in transaction block).
   - **Recommendation:** Implement immediately (data integrity).

4. **Retry Semantics for Embeddings** (Medium Impact)
   - **Why:** Transient API failures fail entire KB ingestion; no recovery.
   - **Effort:** Medium (add retry loop with backoff).
   - **Recommendation:** Implement in phase 3 (production resilience).

5. **Cache Invalidation on KB Mutation** (Low Impact)
   - **Why:** KB config updates don't invalidate in-memory cache; stale reads until restart.
   - **Effort:** Low (add invalidation call in update endpoint).
   - **Recommendation:** Implement in phase 3 (operational UX).

---

## 5. Answer: "Can I Swap a KB's Embedding Model Today Without Silent Corruption?"

**No.** Here's why:

1. **No embedding dimension stored:** When you swap from "text-embedding-3-small" (1536) to "text-embedding-3-large" (3072), the KB's config is updated but the stored dimension is lost.
2. **Next load infers new dimension:** On the next KB load/search, the embedder infers 3072 from the new model name.
3. **Column type mismatch:** PGVector column is still typed `VECTOR(1536)` (created at first load). Inserting a 3072-dim vector either fails or silently truncates.
4. **No validation:** There's no check comparing inferred dimension to stored dimension, so mismatches go undetected until queries fail or return nonsense.

**Fix:** Store `embedding_dimension` on the KB record. On search, compare inferred dim to stored dim and raise an error if they mismatch (see section 2.2).

---

## 6. Surprises & Observations

1. **Multi-Vector Field Wiring:** Only "title", "section_title", "summary", "description", "context" are hardwired in search. Custom fields accepted but silently unused (see section 2.6).
2. **Deterministic Results:** RRF and semantic search both use doc ID as tiebreaker (`id ASC`), ensuring stable top-k ordering (good design).
3. **Tenancy Enforcement:** Tenant context is correctly inherited on all ingestion paths (DB, S3, embeddings). No data leakage detected.
4. **Pool Caching:** PGVector pools are cached by DSN; embedding dimension changes don't auto-flush the pool (potential source of silent corruption if combined with Issue #2).
5. **LiteLLM Retry:** LiteLLM library itself has built-in retry logic, but the embedder doesn't use it—all retries are delegated to the caller (KB ingestion).

