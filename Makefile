# =============================================================================
# AgentFlow Makefile - Convenient shortcuts for Docker operations
# =============================================================================

.PHONY: help start dev stop logs status build clean test test-ci-local test-skip-policy format lint security db-setup db-migrate db-check db-reset db-shell db-shell-local db-current db-history db-heads db-upgrade db-downgrade db-seed seed-agents seed-tools seed-all db-migrate-docker seed-agents-docker seed-tools-docker seed-all-docker db-new-migration

# Default target
.DEFAULT_GOAL := help

# Colors for output
YELLOW := \033[1;33m
GREEN := \033[0;32m
BLUE := \033[0;34m
RED := \033[0;31m
NC := \033[0m

# Variables
DOCKER_COMPOSE := docker-compose
SCRIPT_DIR := ./docker
# When running scripts in Docker, force DB host to the compose service name
DOCKER_DATABASE_URL := postgresql://postgres:postgres@postgres:5432/agentflow

help: ## Show this help message
	@echo -e "$(BLUE)AgentFlow Docker Commands$(NC)\n"
	@echo -e "$(YELLOW)Quick Start:$(NC)"
	@echo -e "  make start          - Start production environment"
	@echo -e "  make dev            - Start development environment"
	@echo -e "  make stop           - Stop all services"
	@echo ""
	@echo -e "$(YELLOW)Available Commands:$(NC)"
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  $(GREEN)%-15s$(NC) %s\n", $$1, $$2}' $(MAKEFILE_LIST)

start: ## Start production environment
	@echo -e "$(BLUE)Starting AgentFlow production environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh start

dev: ## Start development environment with hot reload
	@echo -e "$(BLUE)Starting AgentFlow development environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh dev

dev-db: ## Start development environment with database
	@echo -e "$(BLUE)Starting AgentFlow development with database...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh dev --with-db

prod-full: ## Start production with database (proxy requires nginx/ config)
	@echo -e "$(BLUE)Starting full production stack...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh start --with-db

stop: ## Stop all services
	@echo -e "$(YELLOW)Stopping all services...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh stop

restart: stop start ## Restart production services

restart-dev: stop dev ## Restart development services

logs: ## Show application logs
	@$(SCRIPT_DIR)/docker-start.sh logs

logs-follow: ## Follow application logs in real-time
	@$(SCRIPT_DIR)/docker-start.sh logs --follow

status: ## Show service status and health
	@$(SCRIPT_DIR)/docker-start.sh status

build: ## Build Docker images
	@echo -e "$(BLUE)Building Docker images...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh build

build-no-cache: ## Build Docker images without cache
	@echo -e "$(BLUE)Building Docker images (no cache)...$(NC)"
	@$(DOCKER_COMPOSE) build --no-cache

clean: ## Clean up containers and volumes
	@echo -e "$(YELLOW)Cleaning up AgentFlow environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh clean

# Development commands
shell: ## Access shell in running container
	@echo -e "$(BLUE)Accessing AgentFlow container shell...$(NC)"
	@$(DOCKER_COMPOSE) exec agentflow bash || $(DOCKER_COMPOSE) exec agentflow-dev bash

shell-root: ## Access shell as root user
	@echo -e "$(BLUE)Accessing AgentFlow container shell as root...$(NC)"
	@$(DOCKER_COMPOSE) exec --user root agentflow bash || $(DOCKER_COMPOSE) exec --user root agentflow-dev bash

test: ## Run core tests using unified runner
	@echo -e "$(BLUE)Running core tests...$(NC)"
	@$(DOCKER_COMPOSE) exec agentflow-dev python tests/runners/unified_test_runner.py --profile core || echo -e "$(RED)Development container not running. Start with 'make dev' first.$(NC)"

test-quick: ## Run quick tests for development feedback
	@echo -e "$(BLUE)Running quick tests...$(NC)"
	@$(DOCKER_COMPOSE) exec agentflow-dev python tests/runners/unified_test_runner.py --profile quick || echo -e "$(RED)Development container not running. Start with 'make dev' first.$(NC)"

test-ci: ## Run CI-safe comprehensive tests
	@echo -e "$(BLUE)Running CI tests...$(NC)"
	@$(DOCKER_COMPOSE) exec agentflow-dev bash -lc "./scripts/run_ci_tests.sh" || echo -e "$(RED)Development container not running. Start with 'make dev' first.$(NC)"

test-ci-local: ## Run the same CI test command locally (requires venv + local services)
	@echo -e "$(BLUE)Running CI tests locally...$(NC)"
	@PYTHON_BIN=venv/bin/python ./scripts/run_ci_tests.sh

test-skip-policy: ## Enforce unconditional pytest skip decorator allowlist
	@echo -e "$(BLUE)Checking skip policy...$(NC)"
	@venv/bin/python scripts/check_unconditional_test_skips.py

test-verbose: ## Run tests with verbose output
	@echo -e "$(BLUE)Running tests (verbose)...$(NC)"
	@$(DOCKER_COMPOSE) exec agentflow-dev python tests/runners/unified_test_runner.py --profile core --verbose || echo -e "$(RED)Development container not running. Start with 'make dev' first.$(NC)"

format: ## Format code with ruff (local)
	@echo -e "$(BLUE)Formatting code...$(NC)"
	@ruff format .

lint: ## Run linter (local)
	@echo -e "$(BLUE)Running linter...$(NC)"
	@ruff check . --fix

type-check: ## Run type checker (local)
	@echo -e "$(BLUE)Running type checker...$(NC)"
	@pyright

# Database commands
db-setup: ## Set up local PostgreSQL database (non-Docker)
	@echo -e "$(BLUE)Setting up local PostgreSQL database...$(NC)"
	@bash scripts/local-postgres-setup.sh

db-migrate: ## Run database migrations (main database)
	@echo -e "$(BLUE)Running database migrations...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/db_migrate.py

db-migrate-all: ## Run migrations on main and all tenant databases
	@echo -e "$(BLUE)Running migrations on all databases...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && bash scripts/migrate_all_databases.sh

db-migrate-docker: ## Run database migrations inside Docker (all databases)
	@echo -e "$(BLUE)Running database migrations in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@sleep 3
	@$(DOCKER_COMPOSE) --profile migrate run --rm db-migrate

db-migrate-main-docker: ## Run migrations on main database only (Docker)
	@echo -e "$(BLUE)Running main database migrations in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@$(DOCKER_COMPOSE) --profile development run --rm -e DATABASE_URL=$(DOCKER_DATABASE_URL) agentflow-dev python scripts/db_migrate.py

db-check: ## Verify database setup and health
	@echo -e "$(BLUE)Checking database setup...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/check_database.py

db-reset: ## Reset local database (WARNING: Deletes all data)
	@echo -e "$(YELLOW)⚠️  WARNING: This will delete all data!$(NC)"
	@bash scripts/reset-local-db.sh

db-shell: ## Access PostgreSQL shell (Docker)
	@echo -e "$(BLUE)Accessing PostgreSQL shell...$(NC)"
	@$(DOCKER_COMPOSE) --profile database exec postgres psql -U postgres -d agentflow

db-shell-local: ## Access local PostgreSQL shell (non-Docker)
	@echo -e "$(BLUE)Accessing local PostgreSQL shell...$(NC)"
	@psql $$DATABASE_URL || psql -U postgres -d agentflow

# Migration management commands
db-current: ## Show current migration revision
	@echo -e "$(BLUE)Current migration revision:$(NC)"
	@source venv/bin/activate 2>/dev/null || true && alembic current

db-history: ## Show migration history
	@echo -e "$(BLUE)Migration history:$(NC)"
	@source venv/bin/activate 2>/dev/null || true && alembic history --verbose

db-heads: ## Show migration heads (detect conflicts)
	@echo -e "$(BLUE)Checking migration heads...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && alembic heads || echo -e "$(RED)Error checking heads$(NC)"
	@HEAD_COUNT=$$(source venv/bin/activate 2>/dev/null && alembic heads 2>/dev/null | grep -c "^[a-f0-9]" || echo "0"); \
	if [ "$$HEAD_COUNT" -gt 1 ]; then \
		echo -e "$(RED)❌ Multiple heads detected! Migration conflict exists.$(NC)"; \
		echo -e "$(YELLOW)Run: alembic merge -m 'merge heads' <rev1> <rev2>$(NC)"; \
	elif [ "$$HEAD_COUNT" -eq 1 ]; then \
		echo -e "$(GREEN)✓ Single head - no conflicts$(NC)"; \
	fi

db-upgrade: ## Upgrade database to latest migration
	@echo -e "$(BLUE)Upgrading database to latest migration...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && alembic upgrade head

db-downgrade: ## Downgrade database by one migration
	@echo -e "$(YELLOW)⚠️  Downgrading database by one migration...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && alembic downgrade -1

db-new-migration: ## Create new migration with numbered revision ID (usage: make db-new-migration MSG="...")
	@echo -e "$(BLUE)Creating a new migration...$(NC)"
	@test -n "$(MSG)" || (echo -e "$(RED)MSG is required. Example: make db-new-migration MSG=\"add artifacts table\"$(NC)" && exit 1)
	@source venv/bin/activate 2>/dev/null || true && python3 scripts/new_migration.py "$(MSG)"

db-seed: ## Seed database with development data
	@echo -e "$(BLUE)Seeding database with development data...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/seed-dev-data.py

# System agent and tool seeding
seed-agents: ## Seed system agents from decorated classes to database
	@echo -e "$(BLUE)Seeding system agents to database...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/seed_system_agents.py --sync-relationships

seed-agents-docker: ## Seed system agents inside Docker (compose Postgres)
	@echo -e "$(BLUE)Seeding system agents in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@$(DOCKER_COMPOSE) --profile development run --rm -e DATABASE_URL=$(DOCKER_DATABASE_URL) agentflow-dev python scripts/seed_system_agents.py --sync-relationships

seed-tools: ## Validate and report on system tools
	@echo -e "$(BLUE)Validating system tools...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/seed_system_tools.py

seed-tools-docker: ## Seed system tools inside Docker (compose Postgres)
	@echo -e "$(BLUE)Seeding system tools in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@$(DOCKER_COMPOSE) --profile development run --rm -e DATABASE_URL=$(DOCKER_DATABASE_URL) agentflow-dev python scripts/seed_system_tools.py

seed-all: seed-agents seed-tools ## Seed all system agents and validate tools
	@echo -e "$(GREEN)✅ System seeding complete!$(NC)"

seed-all-docker: seed-agents-docker seed-tools-docker ## Seed all system agents/tools inside Docker
	@echo -e "$(GREEN)✅ Docker system seeding complete!$(NC)"

sync-code: ## Sync code-defined agents/tools to current tenant DB
	@echo -e "$(BLUE)Syncing code-defined agents/tools...$(NC)"
	@source venv/bin/activate 2>/dev/null || true && python scripts/seed_system_agents.py

redis-shell: ## Access Redis shell
	@echo -e "$(BLUE)Accessing Redis shell...$(NC)"
	@$(DOCKER_COMPOSE) exec redis redis-cli

# Monitoring and debugging
monitor: ## Monitor resource usage
	@echo -e "$(BLUE)Monitoring container resource usage...$(NC)"
	@docker stats agentflow-server agentflow-dev agentflow-redis agentflow-postgres 2>/dev/null || echo -e "$(YELLOW)No containers running$(NC)"

health: ## Check service health
	@echo -e "$(BLUE)Checking service health...$(NC)"
	@curl -s -f http://localhost:8000/ > /dev/null && echo -e "$(GREEN)✅ Production (8000): Healthy$(NC)" || echo -e "$(RED)❌ Production (8000): Unhealthy$(NC)"
	@curl -s -f http://localhost:8001/ > /dev/null && echo -e "$(GREEN)✅ Development (8001): Healthy$(NC)" || echo -e "$(YELLOW)⚠️  Development (8001): Not running$(NC)"

debug: ## Show debug information
	@echo -e "$(BLUE)Debug Information:$(NC)"
	@echo -e "$(YELLOW)Docker Version:$(NC)"
	@docker --version
	@echo -e "$(YELLOW)Docker Compose Version:$(NC)"
	@$(DOCKER_COMPOSE) --version
	@echo -e "$(YELLOW)Container Status:$(NC)"
	@$(DOCKER_COMPOSE) ps
	@echo -e "$(YELLOW)Container Resource Usage:$(NC)"
	@docker stats --no-stream agentflow-server agentflow-dev 2>/dev/null || echo "No containers running"

# Security commands
security-scan: ## Scan Docker images for vulnerabilities
	@echo -e "$(BLUE)Scanning for security vulnerabilities...$(NC)"
	@docker scout quickview agentflow:latest 2>/dev/null || echo -e "$(YELLOW)Docker Scout not available. Consider running: docker scout cves agentflow:latest$(NC)"

# Maintenance commands
update: ## Pull latest base images and rebuild
	@echo -e "$(BLUE)Updating base images and rebuilding...$(NC)"
	@docker pull python:3.11-slim
	@docker pull redis:7-alpine
	@docker pull postgres:15-alpine
	@$(MAKE) build

prune: ## Clean up unused Docker resources
	@echo -e "$(YELLOW)Cleaning up unused Docker resources...$(NC)"
	@docker system prune -f
	@docker volume prune -f

backup-volumes: ## Backup Docker volumes
	@echo -e "$(BLUE)Backing up Docker volumes...$(NC)"
	@mkdir -p ./backups
	@docker run --rm -v agentflow_agentflow_uploads:/data -v $(PWD)/backups:/backup alpine tar czf /backup/uploads-$(shell date +%Y%m%d-%H%M%S).tar.gz -C /data .
	@docker run --rm -v agentflow_redis_data:/data -v $(PWD)/backups:/backup alpine tar czf /backup/redis-$(shell date +%Y%m%d-%H%M%S).tar.gz -C /data .
	@echo -e "$(GREEN)✅ Backups created in ./backups/$(NC)"

# Environment setup
setup: ## Initial setup - create environment file
	@echo -e "$(BLUE)Setting up AgentFlow environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh help
	@echo -e "$(YELLOW)Next steps:$(NC)"
	@echo -e "1. Run '$(GREEN)make start$(NC)' to begin setup"
	@echo -e "2. Add your OpenAI API key to .env file"
	@echo -e "3. Run '$(GREEN)make start$(NC)' again to start the application"

# Quick development workflow
quick-dev: ## Quick development setup (build + start dev)
	@$(MAKE) build
	@$(MAKE) dev

# Production deployment workflow
deploy: ## Production deployment workflow
	@echo -e "$(BLUE)Production deployment workflow...$(NC)"
	@$(MAKE) build
	@$(MAKE) start
	@$(MAKE) db-migrate
	@$(MAKE) sync-code
	@$(MAKE) health
	@echo -e "$(GREEN)✅ Deployment complete!$(NC)"

# Show useful URLs
urls: ## Show application URLs
	@echo -e "$(BLUE)AgentFlow URLs:$(NC)"
	@echo -e "Production:   $(GREEN)http://localhost:8000$(NC)"
	@echo -e "Development:  $(GREEN)http://localhost:8001$(NC)"
	@echo -e "PostgreSQL:   $(GREEN)postgresql://agentflow:agentflow123@localhost:5432/agentflow$(NC)"
	@echo -e "Redis:        $(GREEN)redis://localhost:6379$(NC)"
	@echo -e "Health Check: $(GREEN)curl http://localhost:8000/$(NC)"
