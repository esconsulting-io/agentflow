# Database Migration Conflicts - Resolution Guide

## Overview

In a multi-developer environment, migration conflicts occur when multiple developers create database migrations on different branches that are later merged. This guide explains how to detect, prevent, and resolve migration conflicts.

## Understanding Migration Conflicts

### What is a Migration Conflict?

A migration conflict happens when:
1. Developer A creates migration `abc123` on branch `feature-a`
2. Developer B creates migration `def456` on branch `feature-b`
3. Both migrations have `down_revision` pointing to the same parent migration
4. Both branches are merged to main

Result: The database migration history has **two heads** (multiple possible "next" migrations), causing Alembic to fail.

### Why Are They a Problem?

- Alembic can't determine which migration to run next
- `alembic upgrade head` fails with "Multiple head revisions are present"
- Other developers can't run migrations
- Deployments fail

---

## Detection

### Automatic Detection (CI)

Our CI pipeline automatically detects migration conflicts:

```yaml
# .github/workflows/ci.yml
- name: Initialize database
  run: |
    # Check for migration conflicts
    HEAD_COUNT=$(alembic heads | grep -c "^[a-f0-9]" || echo "0")
    if [ "$HEAD_COUNT" -gt 1 ]; then
      echo "❌ ERROR: Multiple migration heads detected!"
      exit 1
    fi
```

**When CI fails with migration conflict:**
- Check the CI logs
- Look for "Multiple migration heads detected"
- Follow resolution steps below

### Manual Detection

```bash
# Check for multiple heads
make db-heads

# Or directly with alembic
alembic heads

# If output shows multiple revisions, you have a conflict
```

**Example conflict output:**
```
abc123def456 (feature-a) (head)
789xyz012345 (feature-b) (head)
```

---

## Prevention

### Before Creating a Migration

**ALWAYS follow these steps:**

```bash
# 1. Pull latest changes from main
git checkout main
git pull

# 2. Update your feature branch
git checkout your-feature-branch
git rebase main  # or merge main into your branch

# 3. Check for existing heads
make db-heads

# 4. Only create migration if there's a single head
alembic revision --autogenerate -m "your description"
```

### Team Communication

- **Coordinate on Slack/Teams**: Announce when creating migrations
- **Check open PRs**: Look for other PRs with migrations
- **Quick merges**: Merge migration PRs promptly to avoid conflicts
- **Small migrations**: Keep migrations focused and small

---

## Resolution

### Step 1: Identify the Conflicting Migrations

```bash
# List all heads
alembic heads

# Show detailed history
alembic history --verbose

# Output will show:
# abc123 (feature-a) (head)
# def456 (feature-b) (head)
# <- both point to same parent
# 012xyz (parent)
```

### Step 2: Merge the Conflicting Heads

```bash
# Merge the two heads into a single migration
alembic merge -m "merge migration heads" abc123 def456

# This creates a NEW migration that:
# - Has both abc123 and def456 as parents (down_revision)
# - Becomes the new single head
# - Contains no actual schema changes (just a merge)
```

**Example merge migration created:**
```python
# migrations/versions/999merge.py
revision = '999merge'
down_revision = ('abc123', 'def456')  # Tuple of both heads
branch_labels = None
depends_on = None

def upgrade() -> None:
    pass  # Empty - just merges the branches

def downgrade() -> None:
    pass  # Empty
```

### Step 3: Update Your Database

```bash
# Apply the merge migration
alembic upgrade head

# Verify single head
make db-heads
# Should now show only one head: 999merge
```

### Step 4: Commit and Push

```bash
# Add the merge migration
git add migrations/versions/999merge_merge_migration_heads.py

# Commit with clear message
git commit -m "chore: merge database migration heads

Resolves conflict between:
- abc123 (feature-a): add user preferences
- def456 (feature-b): add audit logging"

# Push to your branch
git push
```

### Step 5: Test Locally

```bash
# Create fresh test database
createdb agentflow_test
export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow_test"

# Run all migrations
python scripts/db_migrate.py

# Should succeed without errors

# Clean up
dropdb agentflow_test
```

---

## Common Scenarios

### Scenario 1: Your Branch Has the Conflict

**Situation:** Your feature branch has migration conflicts with main.

```bash
# 1. Update from main
git checkout main
git pull
git checkout your-branch
git merge main  # or rebase main

# 2. Check for conflicts
make db-heads

# 3. If multiple heads, merge them
alembic merge -m "merge heads" <head1> <head2>

# 4. Commit and push
git add migrations/
git commit -m "chore: merge migration heads"
git push
```

### Scenario 2: Main Branch Has the Conflict

**Situation:** Two PRs with migrations were merged to main, causing conflict.

```bash
# 1. Checkout main and pull
git checkout main
git pull

# 2. Verify conflict
make db-heads  # Shows multiple heads

# 3. Create merge branch
git checkout -b fix/merge-migration-heads

# 4. Merge the heads
alembic merge -m "merge migration heads" <head1> <head2>

# 5. Test
make db-migrate
make db-check

# 6. Create PR
git add migrations/
git commit -m "chore: merge database migration heads"
git push -u origin fix/merge-migration-heads

# 7. Create PR and get it merged ASAP
```

### Scenario 3: Multiple Developers Hit Conflict

**Situation:** Multiple developers all trying to resolve the same conflict.

**Coordination Strategy:**
1. **First person announces**: "I'm resolving the migration conflict"
2. Others **wait** for the merge migration to be merged
3. Once merged, everyone pulls and continues

**Don't:**
- ❌ Have multiple people create merge migrations simultaneously
- ❌ Ignore the conflict and create more migrations
- ❌ Try to resolve in your feature branch before main is fixed

---

## Best Practices

### For Individual Developers

✅ **DO:**
- Pull from main before creating migrations
- Check `make db-heads` before creating migrations
- Announce on team chat when creating migrations
- Create migrations in separate commits
- Test migrations locally before pushing
- Keep migration PRs small and focused

❌ **DON'T:**
- Create multiple migrations in one PR
- Skip checking for existing migrations
- Edit migrations after they're merged
- Ignore CI failures about migration conflicts

### For Teams

✅ **DO:**
- Review migration PRs quickly
- Merge migration PRs promptly
- Have a designated "migration merger" for the day
- Use feature flags instead of schema changes when possible
- Communicate about upcoming schema changes

❌ **DON'T:**
- Let migration PRs sit for days
- Create migrations without coordination
- Merge multiple migration PRs simultaneously
- Deploy without checking migration status

---

## Troubleshooting

### Problem: "Can't locate revision"

**Cause:** Migration file deleted or database has unknown revision.

**Solution:**
```bash
# Check database revision
alembic current

# If revision doesn't exist in files:
# 1. Restore from git
git checkout <commit> -- migrations/versions/<revision>.py

# 2. Or stamp database to known revision
alembic stamp <known_good_revision>
```

### Problem: Merge migration fails

**Cause:** Actual schema conflicts (both migrations modify same table).

**Solution:**
```bash
# You'll need to manually fix the conflict
# 1. Check what each migration does
alembic history --verbose

# 2. Edit the merge migration to handle conflicts
# Example: if both add columns to same table, ensure both are added

# 3. Test thoroughly
make db-reset
make db-setup
```

### Problem: CI keeps failing with "multiple heads"

**Cause:** Merge migration not yet merged to main.

**Solution:**
1. Check if merge migration PR exists
2. Review and merge it ASAP
3. All other PRs should rebase/merge from main after

---

## Prevention Checklist

Before creating a migration:
- [ ] Pulled latest from main
- [ ] Updated feature branch from main
- [ ] Ran `make db-heads` (shows single head)
- [ ] Announced intention on team chat
- [ ] Checked for open migration PRs

Before merging a migration PR:
- [ ] CI passes (including migration conflict check)
- [ ] Tested locally
- [ ] Reviewed by another developer
- [ ] No other migration PRs being merged simultaneously

---

## Quick Reference

```bash
# Detection
make db-heads                    # Check for conflicts
alembic heads                    # Show all heads
alembic history --verbose        # Show full history

# Resolution
alembic merge -m "msg" <r1> <r2>  # Merge two heads
alembic upgrade head              # Apply migrations
make db-current                   # Verify single head

# Testing
createdb agentflow_test
export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow_test"
make db-migrate
dropdb agentflow_test
```

---

## Getting Help

If you're stuck:
1. Check CI logs for specific error messages
2. Run `make db-heads` and `alembic history` for context
3. Ask in team chat with output from above commands
4. Tag someone who recently created migrations
5. Review this document for your specific scenario

**Remember:** Migration conflicts are normal in multi-developer environments. The key is detecting and resolving them quickly before they block other work.
