# AgentFlow Docker Setup Guide

This guide provides comprehensive instructions for building, deploying, and managing the AgentFlow Python server using Docker and Docker Compose.

## 🚀 Quick Start

### Prerequisites

- Docker 20.10+ and Docker Compose 2.0+
- OpenAI API key
- 4GB+ available RAM (for ML dependencies)

### Basic Setup

```bash
# 1. Clone and navigate to the agentflow directory
cd agentflow

# 2. Copy and configure environment file
cp .env.example .env
# Edit .env and add your OPENAI_API_KEY

# 3. Build and start the production server
docker-compose up -d agentflow redis

# 4. Verify the server is running
curl http://localhost:8000/
```

The server will be available at `http://localhost:8000`

## 📋 Table of Contents

- [Architecture Overview](#architecture-overview)
- [Environment Configuration](#environment-configuration)
- [Deployment Options](#deployment-options)
- [Development Workflow](#development-workflow)
- [Production Deployment](#production-deployment)
- [Scaling and Performance](#scaling-and-performance)
- [Monitoring and Logging](#monitoring-and-logging)
- [Troubleshooting](#troubleshooting)
- [Security Considerations](#security-considerations)

## 🏗️ Architecture Overview

### Multi-Stage Docker Build

The Dockerfile uses a multi-stage build pattern for optimization:

```
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│   Base Stage    │    │ Dependencies    │    │  Production     │
│                 │───▶│     Stage       │───▶│     Stage       │
│ Python 3.11     │    │ Install all     │    │ Final runtime  │
│ System deps     │    │ Python packages │    │ Non-root user   │
└─────────────────┘    └─────────────────┘    └─────────────────┘
```

### Layer Caching Strategy

Dependencies are installed in separate layers by category:
1. **Base dependencies** (FastAPI, Uvicorn) - rarely change
2. **ML/AI libraries** (PyTorch, transformers) - large, stable
3. **Document processing** (PDF, DOCX parsers) - medium stability  
4. **API clients** (OpenAI, Salesforce) - application-specific
5. **Application code** - changes frequently

## ⚙️ Environment Configuration

### Required Variables

```bash
# Minimum required configuration
OPENAI_API_KEY=sk-your-key-here
LOG_LEVEL=INFO
```

### Complete Configuration

See `.env.example` for all available configuration options including:

- **Core Settings**: Logging, server configuration
- **AI/LLM**: OpenAI API settings, model parameters
- **Database**: PostgreSQL and Redis configuration  
- **Knowledge Base**: Vector database and similarity settings
- **External APIs**: Salesforce, web search integrations
- **Security**: JWT, rate limiting, file upload restrictions

## 🔄 Deployment Options

### 1. Development Environment

**Features**: Hot reload, debug logging, source code mounting

```bash
# Start development environment
docker-compose --profile development up -d

# Access development server
curl http://localhost:8001/
```

**Development includes**:
- Source code mounted for hot reload
- Debug logging enabled
- Development tools installed (black, flake8, mypy)
- Separate volumes for dev data

### 2. Production Environment

**Features**: Optimized build, non-root user, health checks

```bash
# Start production environment
docker-compose up -d agentflow redis

# With database support
docker-compose --profile database up -d

# With reverse proxy
docker-compose --profile production --profile proxy up -d
```

### 3. Complete Infrastructure

**Features**: Application + Database + Proxy + Monitoring

```bash
# Full production stack
docker-compose \
  --profile production \
  --profile database \
  --profile proxy \
  up -d
```

## 🛠️ Development Workflow

### Local Development Setup

```bash
# 1. Start development services
docker-compose --profile development up -d agentflow-dev redis

# 2. View logs
docker-compose logs -f agentflow-dev

# 3. Run tests inside container
docker-compose exec agentflow-dev pytest

# 4. Access interactive shell
docker-compose exec agentflow-dev bash

# 5. Format code
docker-compose exec agentflow-dev black .
docker-compose exec agentflow-dev flake8 .
```

### Hot Reload Development

The development container mounts your source code and automatically reloads on changes:

```bash
# Edit any Python file - server automatically restarts
echo "# Updated" >> app/main.py

# Check logs for reload confirmation
docker-compose logs agentflow-dev
```

### Debugging

```bash
# Enable debug logging
echo "LOG_LEVEL=DEBUG" >> .env

# Restart with debug enabled
docker-compose restart agentflow-dev

# Follow debug logs
docker-compose logs -f agentflow-dev
```

## 🚀 Production Deployment

### Security Hardened Production

```bash
# 1. Generate secure secrets
export SECRET_KEY=$(openssl rand -hex 32)
export POSTGRES_PASSWORD=$(openssl rand -hex 16)

# 2. Configure production environment
cat > .env.production << EOF
LOG_LEVEL=WARNING
SECRET_KEY=${SECRET_KEY}
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
WORKERS=4
MAX_MEMORY_MB=4096
ENABLE_METRICS=true
EOF

# 3. Deploy with production settings
docker-compose --env-file .env.production up -d
```

### Resource Limits

The production configuration includes resource limits:

```yaml
deploy:
  resources:
    limits:
      memory: 4G      # Maximum memory usage
      cpus: '2.0'     # Maximum CPU cores
    reservations:
      memory: 2G      # Guaranteed memory
      cpus: '1.0'     # Guaranteed CPU
```

### Health Checks

Built-in health monitoring:

```bash
# Check health status
docker-compose ps

# View health check logs
docker inspect agentflow-server --format='{{.State.Health.Status}}'

# Manual health check
curl -f http://localhost:8000/ || echo "Service unhealthy"
```

## 📊 Scaling and Performance

### Horizontal Scaling

```bash
# Scale application containers
docker-compose up -d --scale agentflow=3

# Use load balancer for distribution
docker-compose --profile proxy up -d nginx
```

### Vertical Scaling

Adjust resource limits in `docker-compose.yml`:

```yaml
deploy:
  resources:
    limits:
      memory: 8G      # Increase for larger models
      cpus: '4.0'     # More CPU for concurrent requests
```

### Performance Tuning

```bash
# Optimize for CPU-bound workloads
export WORKERS=$(($(nproc) * 2))

# Optimize for memory-bound workloads  
export MAX_MEMORY_MB=8192
export WORKERS=2

# Apply optimizations
docker-compose up -d
```

## 📈 Monitoring and Logging

### Log Management

```bash
# View real-time logs
docker-compose logs -f agentflow

# View logs with timestamps
docker-compose logs -t agentflow

# Search logs for errors
docker-compose logs agentflow | grep ERROR

# Export logs
docker-compose logs agentflow > agentflow.log
```

### Log Configuration

Configure structured logging:

```bash
# JSON formatted logs for production
export LOG_FORMAT=json

# Enable metrics endpoint
export ENABLE_METRICS=true

# Configure log levels per component
export LOG_LEVEL=INFO
```

### Health Monitoring

```bash
# Check all service health
docker-compose ps

# Monitor resource usage
docker stats agentflow-server

# Check application metrics
curl http://localhost:9090/metrics
```

## 🔧 Troubleshooting

### Common Issues

#### 1. Build Failures

```bash
# Clear Docker cache
docker system prune -a

# Rebuild without cache
docker-compose build --no-cache agentflow

# Check disk space
docker system df
```

#### 2. Memory Issues

```bash
# Check memory usage
docker stats --no-stream agentflow-server

# Increase memory limits
# Edit docker-compose.yml deploy.resources.limits.memory

# Monitor OOM kills
dmesg | grep -i "killed process"
```

#### 3. API Connection Issues

```bash
# Test OpenAI API connectivity
docker-compose exec agentflow python -c "
import openai
client = openai.OpenAI()
print(client.models.list())
"

# Check network connectivity
docker-compose exec agentflow ping -c 3 api.openai.com

# Verify environment variables
docker-compose exec agentflow env | grep OPENAI
```

#### 4. Permission Issues

```bash
# Check file permissions
docker-compose exec agentflow ls -la /app

# Fix ownership issues
docker-compose exec --user root agentflow chown -R agentflow:agentflow /app

# Check user context
docker-compose exec agentflow whoami
```

### Debug Mode

Enable comprehensive debugging:

```bash
# Enable debug mode
cat >> .env << EOF
DEBUG=true
LOG_LEVEL=DEBUG
ENABLE_DEBUG_LOGGING=true
ENABLE_PROFILING=true
EOF

# Restart with debug settings
docker-compose restart agentflow

# Monitor debug output
docker-compose logs -f agentflow
```

### Performance Debugging

```bash
# Profile memory usage
docker-compose exec agentflow python -m memory_profiler app/main.py

# Profile CPU usage
docker-compose exec agentflow python -m cProfile -o profile.stats app/main.py

# Monitor network connections
docker-compose exec agentflow netstat -tuln
```

## 🔒 Security Considerations

### Production Security Checklist

- [ ] **Secrets Management**: Store API keys in secure secret management system
- [ ] **Non-root User**: Application runs as non-root user (agentflow:1000)
- [ ] **Resource Limits**: Memory and CPU limits configured
- [ ] **Network Security**: Use internal networks for service communication
- [ ] **File Permissions**: Proper file ownership and permissions
- [ ] **Security Updates**: Regularly update base images and dependencies
- [ ] **Log Security**: Ensure logs don't contain sensitive information
- [ ] **HTTPS**: Use TLS/SSL for production deployments

### Secure Configuration

```bash
# Generate secure random secrets
export SECRET_KEY=$(openssl rand -hex 32)
export JWT_SECRET=$(openssl rand -hex 32)

# Use secret management for API keys
export OPENAI_API_KEY_FILE=/run/secrets/openai_api_key

# Enable security headers
export ENABLE_SECURITY_HEADERS=true

# Configure rate limiting
export RATE_LIMIT_REQUESTS_PER_MINUTE=60
export RATE_LIMIT_BURST_SIZE=10
```

### Docker Security

```bash
# Scan for vulnerabilities
docker scout quickview agentflow:latest

# Check for security updates
docker scout cves agentflow:latest

# Run security benchmark
docker run --rm -it --net host --pid host --userns host --cap-add audit_control \
  -v /etc:/etc:ro -v /usr/bin/docker-containerd:/usr/bin/docker-containerd:ro \
  -v /usr/bin/docker-runc:/usr/bin/docker-runc:ro \
  -v /usr/lib/systemd:/usr/lib/systemd:ro \
  -v /var/lib:/var/lib:ro -v /var/run/docker.sock:/var/run/docker.sock:ro \
  --label docker_bench_security \
  docker/docker-bench-security
```

## 📞 Support

For issues and questions:

- **Documentation**: Check this README and inline code comments
- **Logs**: Enable debug logging and check container logs
- **Health Checks**: Use built-in health endpoints for diagnostics
- **Resource Monitoring**: Monitor container resource usage
- **Security**: Follow security best practices and keep dependencies updated

## 🎯 Best Practices Summary

1. **Use multi-stage builds** for optimal image size
2. **Layer dependencies by change frequency** for efficient caching
3. **Run as non-root user** for security
4. **Implement proper health checks** for reliability
5. **Use environment-specific configurations** 
6. **Monitor resource usage and set limits**
7. **Enable structured logging** for production
8. **Keep secrets out of images and logs**
9. **Regularly update dependencies and base images**
10. **Test thoroughly in containerized environments** 