# Fly.io Deployment Fix

## Issue
The deployment failed during the release command phase when trying to run database migrations.

## Solution Applied
1. **Temporarily disabled release_command** in fly.toml to allow initial deployment to succeed
2. Database migrations can be run manually after deployment

## Next Steps

### 1. Deploy the Application First
```bash
fly deploy -a agentflow
```

### 2. Run Database Migrations Manually (After Deployment)

Option A: Run migrations via SSH console
```bash
# SSH into the deployed app
fly ssh console -a agentflow

# Run the migration script
python scripts/migrate.py

# Exit SSH
exit
```

Option B: Run as one-off command
```bash
fly ssh console -a agentflow -C "python scripts/migrate.py"
```

### 3. Verify Database Setup
```bash
# Check if tables were created
fly postgres connect -a agentflow-db -c "\dt agentflow.*"
```

### 4. Re-enable Release Command (Optional)
Once the initial deployment succeeds, you can re-enable the release_command in fly.toml:
```toml
[deploy]
  release_command = "python scripts/migrate.py"
  strategy = "bluegreen"
```

## Alternative: Skip Database for Initial Testing

If you want to deploy without PostgreSQL initially:
```bash
# Deploy without database
fly deploy -a agentflow --env SKIP_MIGRATIONS=true
```

## Common Issues and Solutions

### Issue: Volume size too small (1GB)
The default volume was created at 1GB. To increase:
```bash
fly vol extend agentflow_data -s 20 -a agentflow
```

### Issue: Database not attached
If DATABASE_URL is not set:
```bash
fly postgres attach agentflow-db -a agentflow
```

### Issue: PGVector not installed
If the Postgres database doesn't have PGVector:
```bash
# Connect to database
fly postgres connect -a agentflow-db

# Install extension
CREATE EXTENSION IF NOT EXISTS vector;
```

## Verification Steps

1. **Check deployment status**:
```bash
fly status -a agentflow
```

2. **View logs**:
```bash
fly logs -a agentflow
```

3. **Test health endpoint**:
```bash
curl https://agentflow.fly.dev/health
```

4. **Check environment variables**:
```bash
fly ssh console -a agentflow -C "env | grep DATABASE"
```
