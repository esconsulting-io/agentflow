# AgentFlow Deployment Guide

## Architecture Overview

AgentFlow uses a **database-per-tenant** architecture:
- Each tenant gets their own PostgreSQL database in Aurora
- Database name = tenant name (e.g., `acme-corp`, `syncly`)
- Migrations and code sync are run per-tenant

## Tenant Provisioning Flow

When a new tenant signs up in Syncly, the following must happen:

```
1. Create Database    →  2. Run Migrations    →  3. Sync Code-Defined Data
   (Aurora DB)             (Alembic)              (Agents + Tools)
```

### What Gets Synced

1. **System Agents**: MainAgent, RecordsAgent, MeetingsAgent, EmailsAgent, TasksAgent
2. **Agent Relationships**: MainAgent → sub-agents in `agent_subagents` table  
3. **System Tools**: All code-defined tools (~100+) in `tools` table
4. **Tool Assignments**: Tool → Agent mappings in `agent_tools` table

## Provisioning Options

### Option 1: CLI Script (Primary)

For manual provisioning or CI/CD pipelines:

```bash
cd agentflow
export DATABASE_URL="postgresql://user:pass@aurora-host:5432/postgres"
export POSTGRES_HOST="aurora-host"
export POSTGRES_USER="user"
export POSTGRES_PASSWORD="pass"

./.venv/bin/python -m framework.database.tenant_provisioning new-tenant
```

### Option 2: AWS Lambda

Create a Lambda function that provisions tenants, triggered by tenant signup events:

```python
# lambda_function.py
import asyncio
import os

def handler(event, context):
    os.environ["POSTGRES_HOST"] = event.get("db_host") or os.environ.get("AURORA_HOST")
    os.environ["POSTGRES_USER"] = event.get("db_user") or os.environ.get("AURORA_USER")
    os.environ["POSTGRES_PASSWORD"] = event.get("db_password") or os.environ.get("AURORA_PASSWORD")
    
    from framework.database.tenant_provisioning import TenantProvisioner
    
    tenant = event["tenant"]
    provisioner = TenantProvisioner()
    result = asyncio.run(provisioner.provision_tenant(tenant))
    
    return {
        "statusCode": 200 if not result["errors"] else 500,
        "body": result
    }
```

## ECS/Terraform Integration

### Environment Variables

Your ECS task definition needs these environment variables:

```json
{
  "environment": [
    {"name": "TENANT", "value": "{{ from request or default }}"},
    {"name": "DATABASE_URL", "value": "postgresql://..."},
    {"name": "POSTGRES_HOST", "value": "aurora-cluster.xxx.us-east-1.rds.amazonaws.com"},
    {"name": "POSTGRES_USER", "value": "agentflow"},
    {"name": "POSTGRES_PASSWORD", "valueFrom": "arn:aws:secretsmanager:..."}
  ]
}
```

### Multi-Tenant Request Routing

The application determines tenant from the request:
1. Auth0 token contains tenant claim
2. `TENANT` env var as fallback (for single-tenant deployments)

### Recommended Flow

```
┌─────────────────┐    ┌──────────────────┐    ┌─────────────────┐
│  Syncly App     │───►│  SNS/EventBridge │───►│  Lambda         │
│  (User Signup)  │    │  (Tenant Event)  │    │  (Provision)    │
└─────────────────┘    └──────────────────┘    └─────────────────┘
                                                       │
                                                       ▼
                                               ┌─────────────────┐
                                               │  Aurora Postgres│
                                               │  (New Tenant DB)│
                                               └─────────────────┘
```

## Deployment Checklist

### Datadog LLM Observability

If you want production LLM traces, do this alongside the normal deployment:

1. Set the runtime flags in the app container.
   - `DD_TRACE_ENABLED=true`
   - `DD_LLMOBS_ENABLED=true`
   - `DD_LLMOBS_ML_APP=agentflow` or another lowercase app name
2. Keep `ddtrace` on the minimum supported version.
   - This repo should stay on `ddtrace>=3.17.0` so the Python SDK exposes `LLMObs.annotation_context()`, prompt tracking, and modern Responses API helpers.
3. Decide whether the deployment uses the Datadog Agent or agentless submission.
   - With the local Datadog Agent in `docker-compose.yml`, the app container only needs the tracing/LLMObs flags.
   - If you switch to agentless submission, also provide `DD_SITE` and `DD_API_KEY`.
4. Make sure the code paths are instrumented.
   - `framework/llm/litellm_service.py` should annotate model calls with token, cost, and TTFT metrics.
   - `framework/agents/tool_executor.py` should wrap tool calls in tool spans.
   - `framework/models/executable.py` should keep root execution spans tagged with session/user context.

### Pre-Deployment

- [ ] Aurora cluster is running and accessible from ECS
- [ ] Database credentials in Secrets Manager
- [ ] VPC security groups allow ECS → Aurora traffic

### First Deployment

- [ ] Deploy ECS service with AgentFlow container
- [ ] For each existing tenant, run provisioning manually:
  ```bash
  ./.venv/bin/python -m framework.database.tenant_provisioning <tenant-name>
  ```

### New Tenant Provisioning

- [ ] Hook tenant signup to provisioning (Lambda or API call)
- [ ] Monitor provisioning success/failures

### Code Deployments (Updates)

For each tenant, run one of these:

```bash
# Option A (recommended): one command does migrate + sync
TENANT=$tenant ./.venv/bin/python scripts/db_migrate.py

# Option B: explicit two-step flow
TENANT=$tenant ./.venv/bin/python -m alembic upgrade head
TENANT=$tenant ./.venv/bin/python scripts/seed_system_agents.py
```

System data (agents, tools, KBs, relationships) is also bootstrapped automatically on every server startup and on first request per tenant.

## Troubleshooting

### Missing Sub-Agents or Tools

If a tenant is missing data, re-run the bootstrap:

```bash
TENANT=problem-tenant ./.venv/bin/python scripts/seed_system_agents.py
```

### Migration Issues

Check migration status:
```bash
TENANT=problem-tenant ./.venv/bin/python -m alembic current
TENANT=problem-tenant ./.venv/bin/python -m alembic upgrade head
```

### Schema Mismatches

If migrations ran but schema doesn't match, check `alembic_version` table and compare with expected head revision.
