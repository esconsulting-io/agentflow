# Knowledge-base chunks without a source-object key

`0133_require_kb_source_object_keys` added the check `ck_kb_documents_source_object_key` to `kb_documents`:

```sql
CHECK (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key) NOT VALID
```

`NOT VALID` kept the chunks written before it, so a tenant can still hold rows with a NULL, empty or untrimmed
`s3_key`. These are the *unkeyed* chunks. The check is never validated, and PostgreSQL applies it to the new version
of every row an `UPDATE` touches. So any statement that changes an unkeyed chunk raises `CheckViolation`, even when
it does not touch `s3_key`.

## What the migrations do

`0489_kb_chunk_embedding_space_fill` and `0500_kb_chunk_embedding_model_required` back-fill every chunk. Their batched
walks (`backfill_v1.run_batched`) skip unkeyed chunks. `migrations/kb_unkeyed_chunks_v1.py` fills those chunks in one
PL/pgSQL `DO` statement. That statement drops the check, updates the rows and adds the check back `NOT VALID`, so all
three steps commit or roll back together. The rows keep their `s3_key` as it was. Nothing is deleted. The migration
log names each revision that found such rows, with a count.

The check stays `NOT VALID`. Validating it needs every unkeyed chunk repaired or removed. Whether to do that is a
product decision for each tenant, and it is never automatic.

## Read-only audit before a promotion

Run the query below against each tenant database using your deployment's database access procedure. Keep
deployment-specific account, network, task and log configuration in the deployment repository. The query reads only
columns that exist at revision `0476` and runs in a read-only transaction. Record which tenant each result belongs to
and any connection or query failures, so an unaudited tenant cannot be mistaken for one with no unkeyed chunks.

```sql
BEGIN READ ONLY;

SELECT d.kb_id::text, k.name, k.config->>'embedding_model' IS NOT NULL,
       count(*), count(DISTINCT d.document_id),
       count(*) FILTER (WHERE d.s3_key IS NULL), count(*) FILTER (WHERE d.s3_key = ''),
       count(*) FILTER (WHERE d.s3_key <> btrim(d.s3_key)),
       min(d.created_at)::text, max(d.created_at)::text, (array_agg(d.source_file ORDER BY d.id))[1:3]
FROM kb_documents AS d JOIN knowledge_bases AS k ON k.id = d.kb_id
WHERE (d.s3_key IS NOT NULL AND d.s3_key <> '' AND btrim(d.s3_key) = d.s3_key) IS NOT TRUE
GROUP BY 1, 2, 3 ORDER BY 1;

ROLLBACK;
```

The result columns, in order, are `kb_id`, `kb_name`, `kb_has_embedding_model`, `chunks`, `documents`, `null_keys`,
`empty_keys`, `untrimmed_keys`, `first_created`, `last_created` and `sample_source_files`.

### Reading the result

- The query succeeds with no rows on every tenant: no unkeyed chunks were found in that environment. This does not
  rule out other migration failures.
- The query returns rows: this change carries those chunks through `0489` and `0500` and keeps them. Record the tenant,
  KB and counts on the release ticket. Any repair or removal is a separate, explicit decision.
- `kb_has_embedding_model` is `false`: the KB's config has no `embedding_model`. `0500` then leaves those chunks NULL
  and stops at `VALIDATE`, whether or not they are keyed. Resolve that before promoting.
- A tenant connection or query fails: the audit could not read it. Treat that tenant as unaudited.
