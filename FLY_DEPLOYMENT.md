# Fly.io Deployment Guide for AgentFlow

This guide provides comprehensive instructions for deploying AgentFlow to Fly.io with production-ready configurations.

## Table of Contents

- [Prerequisites](#prerequisites)
- [Architecture Overview](#architecture-overview)
- [Initial Setup](#initial-setup)
- [Database Configuration](#database-configuration)
- [Application Deployment](#application-deployment)
- [Environment Variables](#environment-variables)
- [CI/CD Pipeline](#cicd-pipeline)
- [Monitoring & Maintenance](#monitoring--maintenance)
- [Troubleshooting](#troubleshooting)
- [Security Considerations](#security-considerations)

## Prerequisites

1. **Fly.io Account**: Sign up at [fly.io](https://fly.io)
2. **Fly CLI**: Install the Fly CLI:
   ```bash
   # macOS
   brew install flyctl

   # Linux
   curl -L https://fly.io/install.sh | sh

   # Windows
   powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"
   ```

3. **Authentication**: Login to Fly.io:
   ```bash
   fly auth login
   ```

4. **Required Tools**:
   - Git
   - Python 3.11+
   - Docker (optional, for local testing)

## Architecture Overview

AgentFlow on Fly.io consists of:

```
┌─────────────────────────────────────────┐
│            Fly.io Edge Network          │
│                (Global CDN)              │
└─────────────┬───────────────────────────┘
              │
              ▼
┌─────────────────────────────────────────┐
│         Application Instances           │
│     (FastAPI + AgentFlow Backend)       │
│                                         │
│  • Main Region: iad (US East)          │
│  • Auto-scaling: 1-10 instances        │
│  • Memory: 2GB per instance            │
│  • CPU: 2 shared cores                 │
└─────────────┬───────────────────────────┘
              │
              ▼
┌─────────────────────────────────────────┐
│         Persistent Storage              │
│                                         │
│  • Volume: 20GB for file storage       │
│  • Path: /data                         │
│  • Contents:                           │
│    - /data/knowledge_bases             │
│    - /data/uploads                     │
│    - /data/duckdb                      │
│    - /data/chroma                      │
└─────────────┬───────────────────────────┘
              │
              ▼
┌─────────────────────────────────────────┐
│      PostgreSQL with PGVector           │
│                                         │
│  • Version: PostgreSQL 15              │
│  • Extension: PGVector                 │
│  • Size: 10GB initial                  │
│  • High Availability: Optional         │
└─────────────────────────────────────────┘
```

## Initial Setup

### Quick Start

For a complete automated setup, use the provided scripts:

```bash
# 1. Set up PostgreSQL database
chmod +x fly-postgres-setup.sh
./fly-postgres-setup.sh

# 2. Deploy the application
chmod +x fly-deploy.sh
./fly-deploy.sh
```

### Manual Setup

If you prefer manual setup or need to customize:

#### Step 1: Create the Application

```bash
# Create the main application
fly apps create agentflow --region iad

# Create persistent volume for data storage
fly volumes create agentflow_data \
  --app agentflow \
  --region iad \
  --size 20
```

#### Step 2: Deploy the Application

```bash
# Deploy using the custom Dockerfile
fly deploy --app agentflow --dockerfile Dockerfile.fly
```

## Database Configuration

### PostgreSQL with PGVector Setup

AgentFlow uses PostgreSQL with PGVector for:
- Agent persistence with stable IDs (migration 002)
- Conversation and message history
- Knowledge base embeddings
- Tool execution tracking

**Important:** Migrations run automatically via `release_command` in fly.toml.

#### Automated Setup

Run the provided script:

```bash
./fly-postgres-setup.sh
```

This script will:
1. Create a PostgreSQL cluster
2. Enable PGVector extension
3. Set up required schemas and tables
4. Configure indexes for optimal performance

#### Manual Database Setup

```bash
# Create PostgreSQL cluster
fly postgres create \
  --name agentflow-db \
  --region iad \
  --initial-cluster-size 1 \
  --vm-size shared-cpu-1x \
  --volume-size 10

# Attach to your application
fly postgres attach agentflow-db --app agentflow

# Connect to database
fly postgres connect -a agentflow-db

# Run the initialization SQL (from init_pgvector.sql)
\i init_pgvector.sql
```

### Database Schema

The database includes:
- **embeddings**: Vector storage for semantic search
- **documents**: Document metadata and content
- **agent_configs**: Agent configuration storage
- **execution_logs**: Execution history and analytics

## Application Deployment

### Configuration Files

#### fly.toml

The `fly.toml` file configures:
- Application name and region
- Build settings
- Environment variables
- Service ports and protocols
- Health checks
- Persistent volumes
- Auto-scaling rules

#### Dockerfile.fly

Optimized Dockerfile for Fly.io with:
- Multi-stage build for smaller images
- Non-root user for security
- Health check endpoint
- Persistent volume mounting

### Deployment Commands

```bash
# Deploy with blue-green strategy (zero downtime)
fly deploy --strategy bluegreen

# Deploy with immediate strategy (faster, brief downtime)
fly deploy --strategy immediate

# Deploy to specific region
fly deploy --region iad

# Deploy with custom Dockerfile
fly deploy --dockerfile Dockerfile.fly
```

### Scaling

```bash
# Scale horizontally (instance count)
fly scale count 3 --app agentflow

# Scale vertically (instance size)
fly scale vm shared-cpu-2x --memory 4096 --app agentflow

# Auto-scaling configuration (in fly.toml)
[services.concurrency]
  type = "requests"
  soft_limit = 25
  hard_limit = 50
```

## Environment Variables

### Required Secrets

Set these using `fly secrets set`:

```bash
fly secrets set -a agentflow \
  OPENAI_API_KEY=sk-... \
  DATABASE_URL=postgres://...
```

### Optional Secrets

```bash
fly secrets set -a agentflow \
  SALESFORCE_USERNAME=user@example.com \
  SALESFORCE_PASSWORD=password \
  SALESFORCE_SECURITY_TOKEN=token \
  SALESFORCE_DOMAIN=login \
  SNOWFLAKE_ACCOUNT=account \
  SNOWFLAKE_USER=user \
  SNOWFLAKE_PASSWORD=password \
  SNOWFLAKE_WAREHOUSE=warehouse \
  SNOWFLAKE_DATABASE=database \
  SNOWFLAKE_SCHEMA=schema
```

### Environment Variables (Non-Secret)

Set in `fly.toml` under `[env]`:

```toml
[env]
  ENVIRONMENT = "production"
  LOG_LEVEL = "INFO"
  PYTHONPATH = "/app"
  KMP_DUPLICATE_LIB_OK = "TRUE"
  TOKENIZERS_PARALLELISM = "false"
```

## CI/CD Pipeline

### GitHub Actions Setup

1. **Get Fly.io API Token**:
   ```bash
   fly auth token
   ```

2. **Add to GitHub Secrets**:
   - Go to Settings → Secrets → Actions
   - Add `FLY_API_TOKEN` with the token value

3. **Workflow Features**:
   - Automated testing on all PRs
   - Staging deployment on merge to main
   - Production deployment on merge to production branch
   - Manual deployment triggers
   - Automatic rollback on failure

### Deployment Workflow

```mermaid
graph LR
    A[Push to GitHub] --> B[Run Tests]
    B --> C{Tests Pass?}
    C -->|Yes| D[Build Docker Image]
    C -->|No| E[Fail]
    D --> F{Branch?}
    F -->|main| G[Deploy to Staging]
    F -->|production| H[Deploy to Production]
    G --> I[Run Smoke Tests]
    H --> J[Health Checks]
    J -->|Fail| K[Auto Rollback]
    J -->|Pass| L[Success]
```

## Monitoring & Maintenance

### Logs

```bash
# View real-time logs
fly logs -a agentflow

# View last 100 lines
fly logs -a agentflow -n 100

# Filter logs
fly logs -a agentflow | grep ERROR
```

### Metrics

```bash
# View application metrics
fly dashboard metrics -a agentflow

# Check status
fly status -a agentflow

# View resource usage
fly scale show -a agentflow
```

### Health Checks

The application exposes health endpoints:
- `/` - Basic availability check
- `/health` - Detailed health status with component checks

Monitor these endpoints with:
```bash
# Check health endpoint
curl https://agentflow.fly.dev/health

# Continuous monitoring
watch -n 30 'curl -s https://agentflow.fly.dev/health | jq .'
```

### Database Maintenance

```bash
# Connect to database
fly postgres connect -a agentflow-db

# Backup database
fly postgres backup create -a agentflow-db

# List backups
fly postgres backup list -a agentflow-db

# Restore from backup
fly postgres backup restore <backup-id> -a agentflow-db
```

## Troubleshooting

### Common Issues and Solutions

#### 1. Deployment Fails

```bash
# Check deployment logs
fly logs -a agentflow | tail -100

# SSH into container for debugging
fly ssh console -a agentflow

# Check running processes
fly ssh console -a agentflow -C "ps aux"
```

#### 2. Database Connection Issues

```bash
# Verify database is running
fly status -a agentflow-db

# Check connection string
fly postgres config -a agentflow-db

# Test connection
fly postgres connect -a agentflow-db -c "SELECT 1;"
```

#### 3. Memory Issues

```bash
# Check memory usage
fly ssh console -a agentflow -C "free -h"

# Scale up memory
fly scale memory 4096 -a agentflow
```

#### 4. Volume Issues

```bash
# List volumes
fly volumes list -a agentflow

# Check volume usage
fly ssh console -a agentflow -C "df -h /data"

# Extend volume (create new, migrate data)
fly volumes create agentflow_data --size 40 -a agentflow
```

### Debug Commands

```bash
# Interactive shell
fly ssh console -a agentflow

# Run Python shell
fly ssh console -a agentflow -C "python"

# Test API endpoints
fly ssh console -a agentflow -C "curl localhost:8000/health"

# Check environment variables
fly ssh console -a agentflow -C "env | sort"
```

## Security Considerations

### Best Practices

1. **Use Secrets for Sensitive Data**:
   - Never commit secrets to git
   - Use `fly secrets set` for all credentials
   - Rotate secrets regularly

2. **Network Security**:
   - Force HTTPS in fly.toml
   - Use internal networking for database connections
   - Implement rate limiting

3. **Container Security**:
   - Run as non-root user
   - Use minimal base images
   - Keep dependencies updated

4. **Database Security**:
   - Use strong passwords
   - Enable SSL/TLS
   - Regular backups
   - Restrict network access

5. **Monitoring**:
   - Set up alerts for failures
   - Monitor resource usage
   - Track deployment history
   - Audit access logs

### Security Checklist

- [ ] All secrets stored in Fly secrets
- [ ] HTTPS enforced
- [ ] Non-root user in container
- [ ] Database uses SSL
- [ ] Regular security updates
- [ ] Monitoring configured
- [ ] Backup strategy in place
- [ ] Access logs enabled
- [ ] Rate limiting configured
- [ ] CORS properly configured

## Advanced Configuration

### Multi-Region Deployment

```toml
# fly.toml
[[regions]]
  iad = 2  # Primary region
  lhr = 1  # London
  sin = 1  # Singapore
  syd = 1  # Sydney
```

### Custom Domains

```bash
# Add custom domain
fly certs create example.com -a agentflow

# Verify DNS
fly certs check example.com -a agentflow
```

### Blue-Green Deployments

```bash
# Deploy with zero downtime
fly deploy --strategy bluegreen --wait-timeout 300
```

### Staging Environment

```bash
# Create staging app
fly apps create agentflow-staging

# Copy secrets from production
fly secrets import -a agentflow-staging < <(fly secrets export -a agentflow)

# Deploy to staging
fly deploy -a agentflow-staging
```

## Support

For issues or questions:
1. Check Fly.io status: https://status.fly.io
2. Fly.io documentation: https://fly.io/docs
3. Community forum: https://community.fly.io
4. AgentFlow issues: GitHub repository

## License

This deployment configuration is part of the AgentFlow project.
