# Migrating Existing AgentFlow Installation to PostgreSQL

## Overview

This guide helps you migrate an existing AgentFlow installation to PostgreSQL database persistence. This is relevant if you're currently running AgentFlow without `DATABASE_URL` set (using in-memory storage) and want to enable database persistence.

**Important:** In-memory data is **not automatically migrated** to the database. This guide explains how to enable database persistence for future data.

---

## Prerequisites

- Existing AgentFlow installation (running without database)
- PostgreSQL 15+ installed
- PGVector extension available
- Backup of any critical data (if applicable)
- Downtime window (5-15 minutes recommended)

---

## Migration Strategies

### Strategy 1: Fresh Start (Recommended for Development)

**Use when:**
- Development environment
- No critical data to preserve
- Want to start with clean database

**Steps:**

```bash
# 1. Stop AgentFlow
# (Ctrl+C if running in terminal, or stop docker container)

# 2. Set up PostgreSQL database
make db-setup
# This creates database, enables pgvector, runs migrations

# 3. (Optional) Add sample data
make db-seed

# 4. Start AgentFlow with database
python -m uvicorn main:app --reload

# 5. Verify database is working
curl http://localhost:8000/health
# Should show: "database": {"status": "healthy"}
```

**Result:** Clean database with schema ready, no old data.

---

### Strategy 2: Parallel Run (Recommended for Production)

**Use when:**
- Production environment
- Need zero downtime
- Want to test database before full cutover

**Steps:**

```bash
# 1. Set up database WITHOUT stopping current instance
make db-setup

# 2. Deploy new instance with DATABASE_URL (blue-green deployment)
# Old instance: Running without database (port 8000)
# New instance: Running with database (port 8001)

export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow"
python -m uvicorn main:app --host 0.0.0.0 --port 8001 --reload

# 3. Test new instance
curl http://localhost:8001/health
# Verify: "database": {"status": "healthy"}

# 4. Run test conversations on new instance
# Create agent, have conversation, verify it persists after restart

# 5. Switch traffic to new instance (update load balancer/proxy)

# 6. Stop old instance once verified
```

**Result:** Zero downtime migration, old data remains in old instance.

---

### Strategy 3: Staged Migration (For Careful Rollout)

**Use when:**
- Want gradual migration
- Have multiple environments
- Need extensive testing

**Steps:**

**Phase 1: Development (Week 1)**
```bash
# Enable database in dev environment
cd agentflow-dev
make db-setup
# Test all features, verify persistence
```

**Phase 2: Staging (Week 2)**
```bash
# Enable database in staging
# Run full test suite
make test-ci
# Manual QA testing
```

**Phase 3: Production (Week 3)**
```bash
# Enable database in production using Strategy 2 (Parallel Run)
# Monitor for 48 hours
# Rollback plan: Remove DATABASE_URL and restart
```

**Result:** Low-risk gradual rollout with rollback options at each stage.

---

## Detailed Migration Steps

### Step 1: Backup Current State

Even though in-memory data is lost on restart, backup your configuration:

```bash
# Backup agent configurations
cp config/agent_ids.json config/agent_ids.json.backup

# Backup environment variables
cp .env .env.backup

# Backup knowledge bases
tar -czf knowledge_bases_backup.tar.gz knowledge_bases/

# Backup uploads
tar -czf uploads_backup.tar.gz uploads/
```

### Step 2: Install PostgreSQL (if not installed)

**macOS:**
```bash
brew install postgresql@15 pgvector
brew services start postgresql@15
```

**Linux (Ubuntu/Debian):**
```bash
sudo apt-get update
sudo apt-get install postgresql-15 postgresql-15-pgvector
sudo systemctl start postgresql
```

**Docker:**
```bash
docker-compose --profile database up -d postgres
# Wait for postgres to be healthy
docker-compose ps postgres
```

### Step 3: Run Database Setup

```bash
# Automated setup (recommended)
make db-setup

# This will:
# - Create database (agentflow_${USER} or agentflow)
# - Enable pgvector extension
# - Run all migrations
# - Update .env file
# - Verify setup
```

**Manual setup (if make fails):**
```bash
# Create database
createdb agentflow
psql agentflow -c "CREATE EXTENSION IF NOT EXISTS vector;"

# Add to .env
echo "DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow" >> .env

# Run migrations
python scripts/db_migrate.py

# Verify
python scripts/check_database.py
```

### Step 4: Verify Database Configuration

```bash
# Check environment
echo $DATABASE_URL
# Should output: postgresql://postgres:postgres@localhost:5432/agentflow

# Check database health
make db-check

# Should see:
# ✅ DATABASE_URL is set
# ✅ Database is healthy and accessible
# ✅ All database schema checks passed
```

### Step 5: Restart AgentFlow

**Development:**
```bash
# Stop current instance (Ctrl+C)

# Start with database
python -m uvicorn main:app --reload

# Verify
curl http://localhost:8000/health | jq '.checks.database'
```

**Docker:**
```bash
# Stop and restart with database profile
docker-compose down
docker-compose --profile database up -d

# Verify
docker-compose logs agentflow | grep -i database
```

**Production (Fly.io):**
```bash
# Database should already be attached
fly postgres attach agentflow-db -a agentflow

# Deploy (migrations run automatically)
fly deploy -a agentflow

# Verify
fly logs -a agentflow | grep -i migration
curl https://agentflow.fly.dev/health
```

### Step 6: Verify Database Persistence

**Test that data persists:**

```bash
# 1. Create a conversation (via API or UI)
curl -X POST http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello, test persistence"}'

# 2. Restart AgentFlow
# Ctrl+C, then: python -m uvicorn main:app --reload

# 3. Check database directly
make db-shell-local
# Then in psql:
SELECT count(*) FROM conversations;
SELECT count(*) FROM messages;
# Should show data from step 1

# 4. Verify via API
curl http://localhost:8000/api/conversations
# Should show the conversation from step 1
```

---

## Rollback Procedure

If something goes wrong, you can rollback:

### Option 1: Disable Database (Quick Rollback)

```bash
# 1. Stop AgentFlow

# 2. Comment out DATABASE_URL in .env
sed -i.bak 's/^DATABASE_URL=/#DATABASE_URL=/' .env

# 3. Restart AgentFlow
python -m uvicorn main:app --reload

# Result: Back to in-memory mode
```

### Option 2: Restore Previous Version

```bash
# 1. Restore backups
cp .env.backup .env
cp config/agent_ids.json.backup config/agent_ids.json

# 2. Stop new instance

# 3. Start old instance
git checkout previous-version
python -m uvicorn main:app --reload
```

---

## Common Issues & Solutions

### Issue 1: "Extension does not exist"

**Error:**
```
ERROR: extension "vector" does not exist
```

**Solution:**
```bash
# Install pgvector extension
brew install pgvector  # macOS
sudo apt-get install postgresql-15-pgvector  # Linux

# Then enable it
psql agentflow -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

### Issue 2: "Could not connect to database"

**Error:**
```
❌ Database health check failed
```

**Solution:**
```bash
# Check PostgreSQL is running
pg_isready

# Check connection string
echo $DATABASE_URL

# Test connection manually
psql $DATABASE_URL -c "SELECT 1;"

# Check firewall/network
telnet localhost 5432
```

### Issue 3: "Migration failed"

**Error:**
```
alembic.util.exc.CommandError: Can't locate revision
```

**Solution:**
```bash
# Check current state
alembic current

# If database is empty, stamp to latest
alembic stamp head

# Or start fresh
make db-reset
make db-setup
```

### Issue 4: "Performance degradation"

**Symptoms:** App slower after enabling database

**Solutions:**
```bash
# Check database connection pool
# In .env, adjust:
DB_POOL_SIZE=20
DB_MAX_OVERFLOW=40

# Check indexes
make db-shell-local
# In psql:
\d+ agents
\d+ conversations
# Should show indexes on common query columns

# Check query performance
EXPLAIN ANALYZE SELECT * FROM conversations WHERE agent_id = 'xxx';
```

---

## Data Migration (Optional)

If you have critical in-memory data that needs to be preserved, you'll need custom migration logic:

### Example: Export Conversations Before Migration

```python
# scripts/export_conversations.py
# Run BEFORE enabling DATABASE_URL

from framework.services import ServiceRegistry

conversation_store = ServiceRegistry.get("conversation_store")
conversations = conversation_store.list_all()

# Export to JSON
import json
with open('conversations_export.json', 'w') as f:
    json.dump(conversations, f, indent=2, default=str)

print(f"Exported {len(conversations)} conversations")
```

### Example: Import After Database Enabled

```python
# scripts/import_conversations.py
# Run AFTER enabling DATABASE_URL

import json
import asyncio
from framework.database.connection import get_database
from framework.database.base import ConversationData, MessageData

async def import_data():
    db = await get_database()

    with open('conversations_export.json', 'r') as f:
        conversations = json.load(f)

    for conv in conversations:
        conv_data = ConversationData(**conv)
        await db.create_conversation(conv_data)

    print(f"Imported {len(conversations)} conversations")

asyncio.run(import_data())
```

---

## Post-Migration Checklist

After migration is complete:

- [ ] Database health check passes
- [ ] New conversations persist after restart
- [ ] Agents load from database
- [ ] Performance is acceptable
- [ ] Backups configured (see below)
- [ ] Monitoring configured
- [ ] Documentation updated
- [ ] Team notified

---

## Setting Up Backups

### Local Development

```bash
# Add to crontab for daily backups
0 2 * * * pg_dump agentflow | gzip > ~/backups/agentflow_$(date +\%Y\%m\%d).sql.gz

# Restore from backup
gunzip -c ~/backups/agentflow_20250113.sql.gz | psql agentflow
```

### Production (Fly.io)

```bash
# Create backup
fly postgres backup create -a agentflow-db

# List backups
fly postgres backup list -a agentflow-db

# Restore from backup
fly postgres backup restore <backup-id> -a agentflow-db
```

---

## Monitoring Database Health

Add to your monitoring system:

```bash
# Health check endpoint
curl http://localhost:8000/health | jq '.checks.database'

# Direct database check
psql $DATABASE_URL -c "SELECT count(*) FROM agents;"

# Check connection pool
# Add logging to your application
# framework/database/connection.py logs pool statistics
```

---

## Getting Help

If you encounter issues:

1. Check logs: `tail -f logs/agentflow.log`
2. Check database: `make db-check`
3. Review docs: `docs/POSTGRES_DEPLOYMENT.md`
4. Check migration conflicts: `make db-heads`
5. Ask team: Provide output from above commands

---

## Summary

**Quick Migration (Development):**
```bash
make db-setup && python -m uvicorn main:app --reload
```

**Safe Migration (Production):**
1. Set up database (make db-setup)
2. Deploy parallel instance with DATABASE_URL
3. Test thoroughly
4. Switch traffic
5. Monitor for 48 hours
6. Decommission old instance

**Rollback:**
```bash
# Comment out DATABASE_URL in .env, restart
sed -i 's/^DATABASE_URL=/#DATABASE_URL=/' .env
```

**Remember:** Enabling database is **optional** and **non-destructive**. AgentFlow continues to work without it, and you can enable/disable at any time.
