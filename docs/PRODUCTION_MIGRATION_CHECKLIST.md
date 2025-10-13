# Production Database Migration Checklist

## Pre-Migration Preparation

### 1. Environment Verification
- [ ] PostgreSQL 15+ installed in production environment
- [ ] PGVector extension available
- [ ] Database cluster created (Fly.io: `fly postgres create`)
- [ ] Database attached to application (Fly.io: `fly postgres attach`)
- [ ] Connection string set as secret (`fly secrets set DATABASE_URL=...`)
- [ ] Database connection tested (`fly postgres connect -a agentflow-db`)

### 2. Backup Current State
- [ ] Create full application backup
- [ ] Export current agent configurations (`config/agent_ids.json`)
- [ ] Document current environment variables
- [ ] Backup knowledge bases and uploads
- [ ] Take snapshot of current deployment (Fly.io: note current version)

### 3. Staging Environment Test
- [ ] Deploy to staging with DATABASE_URL enabled
- [ ] Run full test suite: `make test-ci`
- [ ] Test agent creation and persistence
- [ ] Test conversation persistence across restarts
- [ ] Test health endpoint shows database status
- [ ] Load test with expected traffic
- [ ] Monitor for memory leaks or connection pool issues
- [ ] Verify migrations run successfully via release_command

### 4. Team Coordination
- [ ] Schedule maintenance window (if downtime strategy)
- [ ] Notify team of deployment time
- [ ] Assign rollback coordinator
- [ ] Prepare communication templates for users
- [ ] Have ops team on standby

---

## Migration Execution

### Phase 1: Pre-Deployment (T-15 minutes)

- [ ] Merge approved PR to main
- [ ] Pull latest main branch
- [ ] Run `make db-heads` locally (verify single head)
- [ ] Review migration file one last time
- [ ] Check CI passed on main
- [ ] Create rollback tag: `git tag pre-postgres-migration`

### Phase 2: Database Setup (T-10 minutes)

**For Fly.io:**
```bash
# Verify database is ready
fly postgres attach agentflow-db -a agentflow
fly status -a agentflow-db

# Test connection
fly postgres connect -a agentflow-db -c "SELECT 1;"

# Verify secrets are set
fly secrets list -a agentflow
# Should show DATABASE_URL
```

**For Self-Hosted:**
```bash
# Test database connection
psql $DATABASE_URL -c "SELECT 1;"

# Verify pgvector extension
psql $DATABASE_URL -c "SELECT * FROM pg_extension WHERE extname = 'vector';"
```

- [ ] Database is running and healthy
- [ ] PGVector extension enabled
- [ ] Connection string verified
- [ ] No existing migration conflicts

### Phase 3: Deployment (T-0)

**Blue-Green Deployment (Zero Downtime):**
```bash
# Deploy new version
fly deploy -a agentflow --strategy bluegreen

# Watch logs during deployment
fly logs -a agentflow

# Monitor for:
# - "Running database migrations..." ✓
# - "Database migrations completed successfully" ✓
# - "Database is healthy and accessible" ✓
# - "Application initialization complete" ✓
```

**Rolling Deployment (Brief Downtime):**
```bash
# Deploy new version
fly deploy -a agentflow --strategy rolling

# Monitor deployment
fly status -a agentflow
```

Checklist during deployment:
- [ ] Release command runs migrations successfully
- [ ] Application starts without errors
- [ ] Health check endpoint returns healthy
- [ ] Database check in health shows "healthy"

### Phase 4: Post-Deployment Verification (T+5 minutes)

```bash
# Check health
curl https://agentflow.fly.dev/health | jq '.'

# Verify database status
curl https://agentflow.fly.dev/health | jq '.checks.database'
# Should show: {"status": "healthy", "message": "Database connection verified"}

# Check logs for errors
fly logs -a agentflow -n 100 | grep -i error

# Test basic functionality
curl https://agentflow.fly.dev/agents
curl https://agentflow.fly.dev/system/info
```

- [ ] Health check returns "healthy"
- [ ] Database check shows "healthy"
- [ ] No error logs
- [ ] Agents endpoint returns data
- [ ] System info endpoint works

### Phase 5: Functional Testing (T+10 minutes)

**Create a test conversation:**
```bash
# Via API
curl -X POST https://agentflow.fly.dev/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "Test database persistence", "agent_id": "master-agent-001"}'

# Get conversation ID from response
CONV_ID="<conversation_id_from_response>"

# Verify it's in database
fly ssh console -a agentflow -C "python -c '
import asyncio
from framework.database.connection import get_database

async def check():
    db = await get_database()
    convs = await db.list_conversations()
    print(f\"Conversations in DB: {len(convs)}\")

asyncio.run(check())
'"
```

Checklist:
- [ ] Can create new conversation via API
- [ ] Conversation persists in database
- [ ] Can retrieve conversation after creation
- [ ] Messages are stored correctly
- [ ] Agent references are correct

### Phase 6: Restart Test (T+15 minutes)

**Critical test - verify persistence across restarts:**

```bash
# Note current instance ID
fly status -a agentflow

# Force restart
fly restart -a agentflow

# Wait for restart
fly logs -a agentflow | grep "startup complete"

# Verify conversation still exists
curl https://agentflow.fly.dev/api/conversations/$CONV_ID
# Should return the conversation created earlier

# Check database integrity
fly ssh console -a agentflow -C "python scripts/check_database.py"
```

- [ ] Application restarts successfully
- [ ] Previous conversations are accessible
- [ ] Agents load from database
- [ ] No data loss

### Phase 7: Load Testing (T+30 minutes)

**Run production load simulation:**

```bash
# Create multiple concurrent conversations
for i in {1..10}; do
  curl -X POST https://agentflow.fly.dev/api/chat \
    -H "Content-Type: application/json" \
    -d "{\"message\": \"Load test $i\"}" &
done
wait

# Monitor database connections
fly ssh console -a agentflow -C "python -c '
from framework.database.postgresql import PostgreSQLDatabase
# Check connection pool stats
'"

# Check for connection pool exhaustion
fly logs -a agentflow | grep -i "pool\|connection"
```

- [ ] Handles concurrent requests
- [ ] No connection pool errors
- [ ] Response times acceptable
- [ ] No memory leaks

---

## Monitoring (First 48 Hours)

### Metrics to Watch

**Application Metrics:**
- [ ] Response time (should be < 500ms for simple requests)
- [ ] Error rate (should be < 0.1%)
- [ ] Memory usage (should be stable, not growing)
- [ ] CPU usage (should be within normal range)

**Database Metrics:**
- [ ] Connection count (should be < pool_size)
- [ ] Query performance (check slow query log)
- [ ] Database CPU/memory (should be < 80%)
- [ ] Disk usage (should have plenty of space)

**Commands:**
```bash
# Application monitoring
fly status -a agentflow
fly dashboard metrics -a agentflow

# Database monitoring
fly postgres db list -a agentflow-db
fly ssh console -a agentflow-db -C "psql -c 'SELECT count(*) FROM pg_stat_activity;'"

# Check for errors
fly logs -a agentflow | grep -i "error\|exception"
```

### Alert Thresholds

Set up alerts for:
- Response time > 2 seconds
- Error rate > 1%
- Database connections > 80% of pool
- Database disk usage > 80%
- Health check failures

---

## Rollback Procedure

### Scenario 1: Migration Fails During Deployment

**Symptoms:**
- Release command fails
- Deployment doesn't complete
- Logs show migration errors

**Rollback:**
```bash
# Fly.io automatically rolls back if release_command fails
# If manual intervention needed:

# 1. Check deployment status
fly releases -a agentflow

# 2. Rollback to previous version
fly releases rollback -a agentflow

# 3. Verify rollback
fly status -a agentflow
curl https://agentflow.fly.dev/health
```

### Scenario 2: Application Starts But Database Unhealthy

**Symptoms:**
- Application running
- Health check shows database "unhealthy"
- Errors in logs about database connection

**Rollback:**
```bash
# Option A: Quick fix - disable database
fly secrets unset DATABASE_URL -a agentflow
fly restart -a agentflow

# Option B: Full rollback
fly releases rollback -a agentflow

# Verify
curl https://agentflow.fly.dev/health | jq '.checks.database'
# Should show: "not_configured" (graceful degradation)
```

### Scenario 3: Performance Degradation

**Symptoms:**
- Application slower than before
- Database connection pool exhausted
- Timeout errors

**Immediate Actions:**
```bash
# 1. Increase connection pool
fly secrets set DB_POOL_SIZE=20 DB_MAX_OVERFLOW=40 -a agentflow
fly restart -a agentflow

# 2. Scale up database
fly scale memory 4096 -a agentflow

# 3. If still bad, rollback
fly releases rollback -a agentflow
```

### Scenario 4: Data Corruption

**Symptoms:**
- Inconsistent data
- Foreign key violations
- Missing records

**Emergency Procedure:**
```bash
# 1. Immediately rollback
fly releases rollback -a agentflow

# 2. Restore database from backup
fly postgres backup list -a agentflow-db
fly postgres backup restore <backup-id> -a agentflow-db

# 3. Re-deploy previous working version
git checkout pre-postgres-migration
fly deploy -a agentflow

# 4. Investigate root cause offline
```

---

## Post-Migration Tasks

### Within 1 Hour
- [ ] Verify health endpoint continuously
- [ ] Check error logs every 10 minutes
- [ ] Monitor database connections
- [ ] Test key user flows manually

### Within 24 Hours
- [ ] Create first database backup
- [ ] Document any issues encountered
- [ ] Update runbook with lessons learned
- [ ] Set up automated monitoring alerts
- [ ] Configure backup schedule (daily recommended)

### Within 1 Week
- [ ] Review database performance metrics
- [ ] Optimize slow queries (if any)
- [ ] Adjust connection pool settings if needed
- [ ] Update team documentation
- [ ] Plan for multi-region if needed

---

## Success Criteria

Migration is considered successful when:

✅ **Immediate (T+30 min):**
- Health endpoint shows database "healthy"
- No errors in logs
- Application responds normally
- Test conversations persist across restarts

✅ **Short-term (T+24 hours):**
- No database-related errors
- Performance meets SLAs
- All features working
- Backups configured

✅ **Long-term (T+1 week):**
- Stable performance
- No data inconsistencies
- Team comfortable with new setup
- Documentation complete

---

## Emergency Contacts

**During Migration Window:**
- **Migration Lead:** [Name/Contact]
- **Database Admin:** [Name/Contact]
- **Ops On-Call:** [Name/Contact]

**Escalation Path:**
1. Check this checklist first
2. Review logs and metrics
3. Contact migration lead
4. Escalate to on-call if needed

**Communication Channels:**
- Slack: #agentflow-deployment
- Email: ops@company.com
- Status Page: status.company.com

---

## Lessons Learned Template

After migration, document:

**What Went Well:**
-
-

**What Could Be Improved:**
-
-

**Action Items:**
-
-

**Metrics:**
- Migration duration: ___ minutes
- Downtime: ___ minutes
- Issues encountered: ___
- Rollbacks needed: ___

---

## Summary

This checklist ensures:
- ✅ Thorough preparation
- ✅ Safe execution
- ✅ Quick rollback if needed
- ✅ Post-migration verification
- ✅ Long-term stability

**Remember:** The application gracefully degrades without database, so rollback is always safe by removing DATABASE_URL.

**Good luck with your migration!**
