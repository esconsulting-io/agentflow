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

1. **System Agents**: MainAgent, SalesforceAgent, MeetingsAgent, EmailsAgent, TasksAgent
2. **Agent Relationships**: MainAgent → sub-agents in `agent_subagents` table  
3. **System Tools**: All code-defined tools (~100+) in `tools` table
4. **Tool Assignments**: Tool → Agent mappings in `agent_tools` table

## Provisioning Options

### Option 1: API Endpoint (Recommended for Integration)

Call the AgentFlow API from your main Syncly backend when a tenant signs up:

```bash
curl -X POST https://agentflow.yourdomain.com/admin/tenant/provision \
  -H "Content-Type: application/json" \
  -d '{"tenant": "new-customer"}'
```

Response:
```json
{
  "tenant": "new-customer",
  "database_created": true,
  "migrations_run": true,
  "data_seeded": true,
  "errors": []
}
```

### Option 2: AWS Lambda

Create a Lambda function that provisions tenants, triggered by tenant signup events:

```python
# lambda_function.py
import asyncio
import os

def handler(event, context):
    # Set connection params from event or secrets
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

### Option 3: CLI Script

For manual provisioning or CI/CD pipelines:

```bash
# From agentflow directory
cd agentflow
source .venv/bin/activate
export DATABASE_URL="postgresql://user:pass@aurora-host:5432/postgres"
export POSTGRES_HOST="aurora-host"
export POSTGRES_USER="user"
export POSTGRES_PASSWORD="pass"

# Provision new tenant
python -m framework.database.tenant_provisioning new-tenant

# Check status
curl http://localhost:8000/admin/tenant/status/new-tenant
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

### Pre-Deployment

- [ ] Aurora cluster is running and accessible from ECS
- [ ] Database credentials in Secrets Manager
- [ ] VPC security groups allow ECS → Aurora traffic

### First Deployment

- [ ] Deploy ECS service with AgentFlow container
- [ ] For each existing tenant, run provisioning manually:
  ```bash
  python -m framework.database.tenant_provisioning <tenant-name>
  ```

### New Tenant Provisioning

- [ ] Hook tenant signup to provisioning (Lambda or API call)
- [ ] Monitor provisioning success/failures

### Code Deployments (Updates)

For each tenant, run one of these:

```bash
# Option A (recommended): one command does migrate + sync
TENANT=$tenant python scripts/db_migrate.py

# Option B: explicit two-step flow
TENANT=$tenant alembic upgrade head
TENANT=$tenant python scripts/sync_code_to_db.py
```

Or call the sync endpoint per tenant after migrations:

```bash
curl -X POST https://agentflow.domain.com/admin/tenant/sync/$tenant
```

Direct calls to `seed_system_agents.py` and `seed_system_tools.py` are internal building blocks; use `sync_code_to_db.py` (or `db_migrate.py`) as the operational entry point.

## Troubleshooting

### Missing Sub-Agents or Tools

If a tenant is missing data, re-run the sync:

```bash
TENANT=problem-tenant python scripts/sync_code_to_db.py --rebuild-relationships
```

### Migration Issues

Check migration status:
```bash
TENANT=problem-tenant alembic current
TENANT=problem-tenant alembic upgrade head
```

### Schema Mismatches

If migrations ran but schema doesn't match, check `alembic_version` table and compare with expected head revision.
