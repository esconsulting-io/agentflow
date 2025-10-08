# PostgreSQL Backend Deployment Guide

This guide covers deploying AgentFlow with PostgreSQL database persistence for agents, conversations, and execution tracking.

## Overview

AgentFlow now supports PostgreSQL for:
- **Agent persistence** - Store agent configurations and load on startup
- **Conversation history** - Track full conversation threads with messages
- **Tool execution tracking** - Record all tool calls with hierarchy
- **Execution metrics** - Monitor token usage, costs, and performance
- **Attachments** - Store file attachment metadata

## Prerequisites

- PostgreSQL 15+ with PGVector extension
- Python 3.11+
- All dependencies from `requirements.txt` installed

## Local Development Setup

### 1. Install PostgreSQL with PGVector

**macOS (Homebrew):**
```bash
brew install postgresql@15 pgvector
brew services start postgresql@15
```

**Linux (Ubuntu/Debian):**
```bash
sudo apt-get install postgresql-15 postgresql-15-pgvector
sudo systemctl start postgresql
```

**Docker:**
```bash
docker run -d \
  --name agentflow-postgres \
  -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=agentflow \
  -p 5432:5432 \
  ankane/pgvector:latest
```

### 2. Create Database

```bash
# Connect to PostgreSQL
psql -U postgres

# Create database
CREATE DATABASE agentflow;

# Connect to the database
\c agentflow

# Enable PGVector extension
CREATE EXTENSION IF NOT EXISTS vector;

# Exit
\q
```

### 3. Set Environment Variable

```bash
# Add to your .env file
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow

# Or export directly
export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow"
```

### 4. Run Migrations

```bash
# Activate virtual environment
source .venv/bin/activate

# Run migrations
python scripts/db_migrate.py
```

### 5. Verify Setup

```bash
# Run validation script
python scripts/check_database.py
```

You should see:
```
✅ DATABASE_URL is set
✅ Database is healthy and accessible
✅ All database schema checks passed
✅ Agent persistence service works
✅ Conversation service works
```

## Fly.io Deployment

### Quick Deployment

Use the provided setup script for automated deployment:

```bash
# 1. Setup PostgreSQL database
./fly-postgres-setup.sh

# 2. Attach database to your app
fly postgres attach agentflow-db -a agentflow

# 3. Deploy application (migrations run automatically)
fly deploy -a agentflow
```

### Manual Deployment Steps

#### 1. Create PostgreSQL Cluster

```bash
fly postgres create \
  --name agentflow-db \
  --region iad \
  --initial-cluster-size 1 \
  --vm-size shared-cpu-1x \
  --volume-size 10
```

#### 2. Connect and Initialize

```bash
# Connect to database
fly postgres connect -a agentflow-db

# Enable PGVector (if not already enabled)
CREATE EXTENSION IF NOT EXISTS vector;

# Exit
\q
```

#### 3. Attach to Application

```bash
fly postgres attach agentflow-db -a agentflow
```

This automatically sets the `DATABASE_URL` secret.

#### 4. Deploy Application

```bash
# Deploy (migrations run via release_command)
fly deploy -a agentflow

# Monitor deployment
fly logs -a agentflow
```

#### 5. Verify Deployment

```bash
# Check health
curl https://agentflow.fly.dev/health

# SSH into instance and run validation
fly ssh console -a agentflow
python scripts/check_database.py
```

## Database Schema

### Tables

1. **agents** - Agent configurations
   - agent_id (PK), name, description, capabilities, config (JSON)
   - Stores: LLM config, system prompts, capability toggles
   - Indexes: name, is_active, capabilities

2. **conversations** - Chat sessions
   - conversation_id (PK), title, agent_id (FK), metadata (JSON)
   - Indexes: agent_id, created_at, is_active

3. **messages** - Individual messages
   - message_id (PK), conversation_id (FK), role, content, tool_calls (JSON)
   - Indexes: conversation_id, timestamp, role, tool_call_id

4. **tool_calls** - Tool execution records
   - call_id (PK), conversation_id (FK), tool_name, input/output (JSON)
   - Tracks: hierarchy (parent/root), depth, duration, status
   - Indexes: conversation_id, tool_name, status, hierarchy fields

5. **execution_metrics** - Performance metrics
   - metric_id (PK), call_id (FK), conversation_id (FK)
   - Tracks: tokens, costs, duration, success/failure
   - Indexes: conversation_id, call_id, execution_type, timestamp

6. **attachments** - File attachments
   - attachment_id (PK), message_id (FK), filename, file_path
   - Indexes: conversation_id, message_id, file_type

7. **knowledge_bases** - KB metadata (created by migrate.py)
   - Managed by existing PGVector integration

## Configuration

### Environment Variables

**Required:**
- `DATABASE_URL` - PostgreSQL connection string (set by `fly postgres attach`)

**Optional:**
- `DB_POOL_SIZE=10` - Connection pool size
- `DB_MAX_OVERFLOW=20` - Maximum overflow connections
- `DB_POOL_TIMEOUT=30` - Connection timeout in seconds
- `DB_POOL_RECYCLE=3600` - Recycle connections after N seconds
- `DB_ECHO=false` - Enable SQLAlchemy query logging
- `SKIP_MIGRATIONS=false` - Skip migrations on startup
- `VERIFY_DATABASE=true` - Verify database health on startup

### Agent ID Configuration

**Default Agent IDs** (config/agent_ids.json):
```json
{
  "MasterAgent": "master-agent-001"
}
```

**Manage Agent IDs:**
```bash
# List all agent IDs
python scripts/manage_agent_ids.py list

# Set custom ID
python scripts/manage_agent_ids.py set MasterAgent custom-id-001

# Ensure agent has persistent ID
python scripts/manage_agent_ids.py ensure MasterAgent
```

## Graceful Degradation

The system works **with or without** DATABASE_URL:

### Without Database (Default Behavior)
- Uses in-memory conversation storage
- Generates new agent IDs on restart
- All features work as before
- No data persistence

### With Database (Enhanced Mode)
- Agents persist across restarts
- Conversation history stored
- Tool execution tracked
- Metrics and analytics available
- Consistent agent IDs maintained

## Operations

### Running Migrations

**Manual migration:**
```bash
python scripts/db_migrate.py
```

**Automatic on deployment:**
Migrations run automatically via `fly.toml` release_command.

**Alembic commands:**
```bash
# Generate new migration
alembic revision --autogenerate -m "description"

# Upgrade to latest
alembic upgrade head

# Downgrade one version
alembic downgrade -1

# Show current version
alembic current

# Show migration history
alembic history
```

### Database Maintenance

**Backup:**
```bash
# Fly.io backup
fly postgres backup create -a agentflow-db

# Local backup
pg_dump -U postgres agentflow > agentflow_backup.sql
```

**Restore:**
```bash
# Fly.io restore
fly postgres backup restore <backup-id> -a agentflow-db

# Local restore
psql -U postgres agentflow < agentflow_backup.sql
```

**Connect to Database:**
```bash
# Fly.io
fly postgres connect -a agentflow-db

# Local
psql -U postgres agentflow
```

## Troubleshooting

### Migration Fails

```bash
# Check database connection
python scripts/check_database.py

# Manually connect and check schema
fly postgres connect -a agentflow-db
\dt  -- List tables
\d agents  -- Describe agents table
```

### Agent IDs Keep Changing

```bash
# Check persistence file
cat config/agent_ids.json

# Set persistent ID
python scripts/manage_agent_ids.py set MasterAgent master-agent-001

# Verify
python scripts/manage_agent_ids.py list
```

### Database Connection Issues

```bash
# Check DATABASE_URL is set
fly ssh console -a agentflow -C "env | grep DATABASE_URL"

# Test connection
fly ssh console -a agentflow
python scripts/check_database.py
```

### Performance Issues

```bash
# Check pool size
export DB_POOL_SIZE=20
export DB_MAX_OVERFLOW=40

# Enable query logging for debugging
export DB_ECHO=true

# Check indexes
psql $DATABASE_URL -c "\d+ agents"
```

## Monitoring

### Health Check

```bash
# HTTP health check includes database status
curl https://agentflow.fly.dev/health
```

### Database Metrics

```bash
# Check table sizes
psql $DATABASE_URL -c "
SELECT
  schemaname,
  tablename,
  pg_size_pretty(pg_total_relation_size(schemaname||'.'||tablename)) AS size
FROM pg_tables
WHERE schemaname = 'public'
ORDER BY pg_total_relation_size(schemaname||'.'||tablename) DESC;
"

# Check row counts
psql $DATABASE_URL -c "
SELECT 'agents' as table, COUNT(*) FROM agents
UNION ALL
SELECT 'conversations', COUNT(*) FROM conversations
UNION ALL
SELECT 'messages', COUNT(*) FROM messages
UNION ALL
SELECT 'tool_calls', COUNT(*) FROM tool_calls;
"
```

### Agent Statistics

```bash
# Via database
psql $DATABASE_URL -c "
SELECT
  COUNT(*) as total_agents,
  SUM(CASE WHEN is_active THEN 1 ELSE 0 END) as active_agents,
  AVG(tool_count) as avg_tools,
  AVG(sub_agent_count) as avg_sub_agents
FROM agents;
"
```

## Security

- **Never commit** DATABASE_URL or credentials
- Use **Fly secrets** for production: `fly secrets set DATABASE_URL=...`
- Enable **SSL/TLS** for database connections in production
- Use **strong passwords** for PostgreSQL users
- **Regularly backup** database data
- **Rotate credentials** periodically

## Best Practices

1. **Always run migrations** before deploying code changes
2. **Test migrations** in staging environment first
3. **Backup database** before major migrations
4. **Monitor database size** and scale volume as needed
5. **Use connection pooling** settings appropriate for your load
6. **Enable query logging** only for debugging (performance impact)
7. **Keep agent IDs consistent** - use persistent IDs in production
8. **Version control** agent_ids.json for team consistency

## Migration Path

### From In-Memory to PostgreSQL

1. **Set DATABASE_URL** in environment
2. **Run migrations** to create schema
3. **Restart application** - agents will be initialized in DB
4. **Verify** agent IDs are persisted
5. **Optional:** Set custom agent IDs via management script

### Rollback to In-Memory

1. **Unset DATABASE_URL** environment variable
2. **Restart application** - falls back to in-memory storage
3. **Data in database** remains intact for future use

## Support

For database-related issues:
- Check `scripts/check_database.py` output
- Review application logs: `fly logs -a agentflow`
- Verify schema: `psql $DATABASE_URL -c "\d+"`
- Test connection: `fly postgres connect -a agentflow-db`
