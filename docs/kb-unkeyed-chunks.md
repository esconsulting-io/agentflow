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

Before this change, one unkeyed chunk stopped the deploy at `0489`. That happened on dev-next on 2026-12-10, on tenant
`syncly`: a test KB had an `appended_doc` chunk with a NULL `s3_key` (ES-1017).

The check stays `NOT VALID`. Validating it needs every unkeyed chunk repaired or removed. Whether to do that is a
product decision for each tenant, and it is never automatic.

## Read-only audit before a promotion

The audit lists the unkeyed chunks on every tenant of an environment. It writes nothing. Each tenant connection sets
`default_transaction_read_only=on`. It runs as a one-off Fargate task on the environment's migration task definition,
on the currently deployed image, inside the private network that can reach the tenant databases. The script uses only
helpers that `v0.10.0rc4` already ships (`framework.tenant_discovery.resolve_tenants` and
`scripts.audit_tenant_migration_heads.connect_readonly_tenant`). It reads only columns that exist at revision `0476`.

For prod-next, run this with credentials for the prod account (609510700480), for example `AWS_PROFILE=syncly-prod`.
Set `ENV=dev-next` to run it against dev-next with `AWS_PROFILE=syncly-dev`.

```bash
set -euo pipefail
ENV="${ENV:-prod-next}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
PREFIX="syncly-agentflow-${ENV}"
CLUSTER="${PREFIX}-cluster"

read -r -d '' AUDIT_PY <<'PY' || true
import json, os
from framework.tenant_discovery import resolve_tenants
from scripts.audit_tenant_migration_heads import connect_readonly_tenant

QUERY = """
SELECT d.kb_id::text, k.name, k.config->>'embedding_model' IS NOT NULL,
       count(*), count(DISTINCT d.document_id),
       count(*) FILTER (WHERE d.s3_key IS NULL), count(*) FILTER (WHERE d.s3_key = ''),
       count(*) FILTER (WHERE d.s3_key <> btrim(d.s3_key)),
       min(d.created_at)::text, max(d.created_at)::text, (array_agg(d.source_file ORDER BY d.id))[1:3]
FROM kb_documents AS d JOIN knowledge_bases AS k ON k.id = d.kb_id
WHERE (d.s3_key IS NOT NULL AND d.s3_key <> '' AND btrim(d.s3_key) = d.s3_key) IS NOT TRUE
GROUP BY 1, 2, 3 ORDER BY 1
"""
FIELDS = ("kb_id", "kb_name", "kb_has_embedding_model", "chunks", "documents", "null_keys", "empty_keys",
          "untrimmed_keys", "first_created", "last_created", "sample_source_files")
report = {}
for tenant in resolve_tenants():
    try:
        with connect_readonly_tenant(tenant, os.environ) as connection:
            rows = connection.execute(QUERY).fetchall()
        report[tenant] = [dict(zip(FIELDS, row)) for row in rows]
    except Exception as error:
        report[tenant] = {"error": f"{type(error).__name__}: {str(error)[:300]}"}
print("KB_UNKEYED_AUDIT " + json.dumps(report, default=str, sort_keys=True), flush=True)
PY

TASK_DEF="$(aws ecs describe-task-definition --task-definition "${PREFIX}-migration" \
  --query 'taskDefinition.taskDefinitionArn' --output text)"
NETWORK="$(aws ecs describe-services --cluster "$CLUSTER" --services "${PREFIX}-background-worker" \
  --query 'services[0].networkConfiguration' --output json)"
OVERRIDES="$(jq -n --arg py "$AUDIT_PY" \
  '{containerOverrides: [{name: "agentflow-migration", command: ["python", "-c", $py]}]}')"

TASK_ARN="$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "$TASK_DEF" \
  --network-configuration "$NETWORK" --overrides "$OVERRIDES" --started-by kb-unkeyed-audit \
  --query 'tasks[0].taskArn' --output text)"
echo "task: $TASK_ARN"
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK_ARN"
aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK_ARN" \
  --query 'tasks[0].containers[0].[exitCode,reason]' --output text

aws logs filter-log-events --log-group-name "/ecs/${PREFIX}/migration" \
  --log-stream-name-prefix "ecs/agentflow-migration/${TASK_ARN##*/}" \
  --filter-pattern '"KB_UNKEYED_AUDIT"' --query 'events[].message' --output text \
  | sed 's/^.*KB_UNKEYED_AUDIT //' | jq .
```

If the log stream prefix does not match, list the streams with
`aws logs describe-log-streams --log-group-name "/ecs/${PREFIX}/migration" --order-by LastEventTime --descending --max-items 3`.

### Reading the result

- Every tenant maps to `[]`: nothing on that environment is unkeyed. `0489` and `0500` would run cleanly even without
  this change.
- A tenant lists rows: this change carries those chunks through `0489` and `0500` and keeps them. Record the tenant,
  KB and counts on the release ticket. Any repair or removal is a separate, explicit decision.
- `kb_has_embedding_model` is `false`: the KB's config has no `embedding_model`. `0500` then leaves those chunks NULL
  and stops at `VALIDATE`, whether or not they are keyed. Resolve that before promoting.
- A tenant maps to `{"error": ...}`: the audit could not read it. Treat that tenant as unaudited.
