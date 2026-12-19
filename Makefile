UNIT_SHARD_TARGETS := test-unit-shard-0 test-unit-shard-1 test-unit-shard-2

# =============================================================================
# AgentFlow Makefile - uv-native developer and Docker workflows
# =============================================================================

.PHONY: help sugarbun-source sync lock check-lock start dev dev-db prod-full stop restart restart-dev logs logs-follow status build build-no-cache clean shell shell-root test test-quick test-unit-parallel $(UNIT_SHARD_TARGETS) test-db test-changed test-env test-ci test-ci-local test-skip-policy test-verbose test-budget-integration coverage format lint rules rules-update rules-test rules-explain new-rule type-check security db-setup db-migrate db-migrate-all db-migrate-docker db-migrate-main-docker db-check db-reset db-shell db-shell-local db-current db-history db-heads db-autogenerate-check db-upgrade db-downgrade db-new-migration db-seed sync-code sync-code-docker redis-shell local-s3-start local-s3-stop s3-create-bucket monitor health doctor debug security-scan update prune backup-volumes

# Default target
.DEFAULT_GOAL := help

# Colors for output
YELLOW := \033[1;33m
GREEN := \033[0;32m
BLUE := \033[0;34m
RED := \033[0;31m
NC := \033[0m

# Variables
DOCKER_COMPOSE ?= $(shell if docker compose version >/dev/null 2>&1; then echo "docker compose"; elif command -v docker-compose >/dev/null 2>&1; then echo "docker-compose"; else echo "docker compose"; fi)
SCRIPT_DIR := ./docker
DOCKER_DATABASE_URL := postgresql://postgres:postgres@postgres:5432/agentflow
UV := uv
UV_RUN := $(UV) run --locked
UV_SYNC := $(UV) sync --locked
PYTHON_BIN := $(UV_RUN) python
ALEMBIC_CMD := $(UV_RUN) alembic
DOCTOR_BASE_URL ?= http://localhost:8001
# Test targets. SHARD=i/N picks the i-th of N database-security shards (1-based, as CI names the jobs).
SHARD ?= 1/1
BASE ?= origin/main
TIER ?= all
TEST_REDIS_URLS := REDIS_URL BUDGET_TEST_REDIS_URL PROVIDER_ACCOUNTING_TEST_REDIS_URL
# Sandbox assets, pinned and placed as .github/actions/test-environment provisions them in CI.
PYODIDE_DIR := $(HOME)/.cache/agentflow-pyodide/assets

help: ## Show this help message
	@echo -e "$(BLUE)AgentFlow Commands$(NC)\n"
	@echo -e "$(YELLOW)Quick Start:$(NC)"
	@echo -e "  make up             - Run the API and the web app locally"
	@echo -e "  make sync           - Create or update the local uv environment"
	@echo -e "  make dev-db         - Start development containers with Postgres"
	@echo -e "  make doctor         - Check local env, Docker, and probes"
	@echo -e "  make test-quick     - Run quick tests locally in the uv environment"
	@echo -e "  make test-unit-parallel - Run CI unit/component shards concurrently and stop each at its first failure"
	@echo ""
	@echo -e "$(YELLOW)Available Commands:$(NC)"
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z0-9_-]+:.*?## / {printf "  $(GREEN)%-15s$(NC) %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.PHONY: preflight
PREFLIGHT_SCRIPT ?= scripts/preflight.py
preflight: ## Check the merged tree against origin/main (FULL=1 runs all PR checks, integration included)
	@uv run --no-project --python 3.11 python "$(PREFLIGHT_SCRIPT)" $(if $(filter 1,$(FULL)),--full)

.PHONY: preflight-local
preflight-local: ## Run every PR check on the merged tree except the integration tests, which hosted CI runs
	@uv run --no-project --python 3.11 python "$(PREFLIGHT_SCRIPT)" --local

.PHONY: preflight-fast
preflight-fast: ## Run all receipt-eligible jobs on the merged tree
	@uv run --no-project --python 3.11 python "$(PREFLIGHT_SCRIPT)" --fast

.PHONY: local local-stop
local: ## Start a persistent single-tenant local API without sign-in (Docker storage, native Python)
ifeq ($(LOCAL_STORAGE_ONLY),1)
	@$(DOCKER_COMPOSE) -f compose.local.yml $(LOCAL_OVERRIDE) up -d --wait
else
	@$(UV_SYNC)
	@$(PYTHON_BIN) scripts/local_dev.py
endif

.PHONY: up
up: ## Start the local API and the web app together (Docker storage, native Python and Node)
	@command -v $(UV) >/dev/null || { echo "uv is not installed. See https://docs.astral.sh/uv/getting-started/installation/"; exit 1; }
	@$(UV) run --no-project --python 3.11 python scripts/local_up.py check
	@$(UV_SYNC)
	@$(PYTHON_BIN) -m scripts.local_up

local-stop: ## Stop this checkout's local storage, preserving conversations and settings
	@$(PYTHON_BIN) scripts/local_dev.py stop

sync: ## Create or update the local uv-managed environment
	@echo -e "$(BLUE)Syncing local environment...$(NC)"
	@$(UV_SYNC)

lock: ## Refresh uv.lock from pyproject.toml
	@echo -e "$(BLUE)Updating uv.lock...$(NC)"
	@$(UV) lock

check-lock: ## Verify uv.lock is up to date
	@echo -e "$(BLUE)Checking uv.lock freshness...$(NC)"
	@$(UV) lock --check

sugarbun-source: ## Fetch the pinned SugarBun source the Docker image builds from
	@bash scripts/fetch_sugarbun_source.sh

start: sugarbun-source ## Start production environment
	@echo -e "$(BLUE)Starting AgentFlow production environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh start

dev: sugarbun-source ## Start development environment with hot reload
	@echo -e "$(BLUE)Starting AgentFlow development environment...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh dev

dev-db: sugarbun-source ## Start development environment with database
	@echo -e "$(BLUE)Starting AgentFlow development with database...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh dev --with-db

dev-db-eval: sugarbun-source ## Start dev environment with database, no hot reload (for eval runs)
	@echo -e "$(BLUE)Starting AgentFlow for evals (hot reload disabled)...$(NC)"
	@UVICORN_RELOAD=false $(SCRIPT_DIR)/docker-start.sh dev --with-db --no-reload

prod-full: sugarbun-source ## Start production with bundled database
	@echo -e "$(BLUE)Starting full production stack...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh start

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

build: sugarbun-source ## Build Docker images
	@echo -e "$(BLUE)Building Docker images...$(NC)"
	@$(SCRIPT_DIR)/docker-start.sh build

build-no-cache: sugarbun-source ## Build Docker images without cache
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

test: ## Run core tests
	@echo -e "$(BLUE)Running core tests...$(NC)"
	@$(UV_RUN) pytest tests/unit tests/component -m "not real_api and not live" --no-cov

test-quick: ## Run quick tests for development feedback
	@echo -e "$(BLUE)Running quick tests...$(NC)"
	@$(UV_RUN) pytest tests/unit -m "not real_api and not live and not performance" --no-cov -x

test-unit-parallel: ## Run all CI unit/component shards concurrently with fail-fast behavior
	@$(MAKE) --no-print-directory -j$(words $(UNIT_SHARD_TARGETS)) $(UNIT_SHARD_TARGETS)

$(UNIT_SHARD_TARGETS): test-unit-shard-%:
	@CI_TEST_SHARD=unit CI_UNIT_SHARD_INDEX=$* CI_UNIT_SHARD_TOTAL=$(words $(UNIT_SHARD_TARGETS)) CI_REPORT_DIR=test-reports/local-unit-$* $(UV_RUN) bash scripts/run_ci_tests.sh -x

test-db: ## Run CI database-security shard SHARD=i/N (default 1/1: the whole tier); needs DATABASE_URL, REDIS_URL
	@case "$(SHARD)" in [1-9]*/[1-9]*) ;; *) echo "usage: make test-db SHARD=i/N (1 <= i <= N)"; exit 2;; esac
	@index=$$(echo "$(SHARD)" | cut -d/ -f1); total=$$(echo "$(SHARD)" | cut -d/ -f2); \
	if [ "$$index" -gt "$$total" ]; then echo "usage: make test-db SHARD=i/N (1 <= i <= N)"; exit 2; fi; \
	if [ -z "$${AGENTFLOW_PYODIDE_DIR:-}" ] && [ -d "$(PYODIDE_DIR)" ]; then export AGENTFLOW_PYODIDE_DIR="$(PYODIDE_DIR)"; fi; \
	CI_TEST_SHARD=serial CI_CHECK_TEST_SKIPS=0 \
	CI_SERIAL_SHARD_INDEX=$$((index - 1)) CI_SERIAL_SHARD_TOTAL=$$total \
	CI_REPORT_DIR=test-reports/local-serial-$$index \
	OPENAI_API_KEY=dummy-openai-key-for-testing DEV_AUTH_BYPASS=true \
	BUDGET_TEST_REDIS_URL="$${BUDGET_TEST_REDIS_URL:-$${REDIS_URL%/*}/1}" \
	PROVIDER_ACCOUNTING_TEST_REDIS_URL="$${PROVIDER_ACCOUNTING_TEST_REDIS_URL:-$${REDIS_URL:-}}" \
	$(UV_RUN) bash scripts/run_ci_tests.sh $(ARGS)

test-changed: ## Run tests related to files changed vs BASE (default origin/main); TIER=unit skips database tests
	@# One session per tier, as in CI: unit tests assume no configured service, and database tests configure them.
	@status=0; selected=; ran=; \
	for tier in $(if $(filter unit,$(TIER)),unit,unit database); do \
		tests="$$($(PYTHON_BIN) scripts/changed_tests.py --base "$(BASE)" --tier "$$tier")" || exit $$?; \
		[ -n "$$tests" ] || continue; \
		selected=1; echo "$$tests" | sed 's/^/  /'; \
		services=; [ "$$tier" = database ] || services="env -u DATABASE_URL $(addprefix -u ,$(TEST_REDIS_URLS))"; \
		$$services $(UV_RUN) pytest $$tests -m "not real_api and not live and not performance" --no-cov $(ARGS); \
		code=$$?; \
		if [ $$code -ne 5 ]; then ran=1; [ $$code -eq 0 ] || status=$$code; fi; \
	done; \
	if [ -z "$$selected" ]; then echo "No tests relate to the files changed against $(BASE)."; exit 0; fi; \
	[ -n "$$ran" ] || exit 5; \
	exit $$status

test-env: ## Provision the sandbox test assets CI uses (Pyodide, semantic model) and check SugarBun; safe to re-run
	@$(PYTHON_BIN) -c "from framework.tools.sandbox.sugarbun_sdk import sugarbun_runtime_ready as ready; \
		import sys; sys.exit(0 if ready() else 1)" || echo "SugarBun is not installed: build the wheel from \
		esconsulting-io/sugarbun at $$(cat sandbox/sugarbun.ref) (scripts/build-wheel.sh) and uv pip install it."
	@python3 -I scripts/fetch_pyodide_assets.py "$(PYODIDE_DIR)"
	@$(PYTHON_BIN) scripts/prefetch_semantic_model.py
	@command -v redis-server >/dev/null || echo "Optional: install redis-server for the Redis crash and restart tests."
	@echo "make test-db uses these automatically. For other runs:"
	@echo "  export AGENTFLOW_PYODIDE_DIR=$(PYODIDE_DIR)"

test-ci: ## Run CI-safe comprehensive tests
	@echo -e "$(BLUE)Running CI tests...$(NC)"
	@$(UV_RUN) bash scripts/run_ci_tests.sh

test-ci-local: ## Run the same CI test command locally (requires local services)
	@echo -e "$(BLUE)Running CI tests locally...$(NC)"
	@./scripts/run_ci_tests.sh $(CI_TEST_ARGS)

test-skip-policy: ## Reject unconditional pytest skips (rule TEST-2/unconditional-skip)
	@echo -e "$(BLUE)Checking skip policy...$(NC)"
	@$(PYTHON_BIN) scripts/check_unconditional_test_skips.py

test-verbose: ## Run tests with verbose output
	@echo -e "$(BLUE)Running tests (verbose)...$(NC)"
	@$(UV_RUN) pytest tests/unit tests/component -m "not real_api and not live" --no-cov -vv

test-budget-integration: ## Run the full local PostgreSQL/Redis budget integration suite
	@./scripts/run_budget_lab.sh integration

coverage: ## Run core tests with opt-in coverage reporting
	@echo -e "$(BLUE)Running core tests with coverage...$(NC)"
	@$(UV_RUN) pytest tests/unit tests/component -m "not real_api and not live" \
		--cov=framework --cov=app --cov=tools --cov-report=term-missing

format: ## Format code with ruff (local)
	@echo -e "$(BLUE)Formatting code...$(NC)"
	@$(UV_RUN) ruff format .

lint: ## Run linter (local)
	@echo -e "$(BLUE)Running linter...$(NC)"
	@$(UV_RUN) ruff check . --fix

rules: ## Run every enforced code rule (rules/; extra flags via ARGS="--paths app")
	@$(PYTHON_BIN) scripts/af_rules.py $(ARGS)

rules-update: ## Lower rule baseline counts after fixes, and seed newly added ratchet rules
	@$(PYTHON_BIN) scripts/af_rules.py --update

rules-test: ## Test the rules engine and every rule's bad/good fixtures
	@$(UV_RUN) pytest tests/unit/rules -q --no-cov

rules-explain: ## Explain a rule (usage: make rules-explain ID=ERR-4)
	@$(PYTHON_BIN) scripts/af_rules.py --explain "$(ID)"

new-rule: ## Scaffold a rule file and fixtures (usage: make new-rule ID=ERR-9/short-name)
	@test -n "$(ID)" || (echo "usage: make new-rule ID=ERR-9/short-name" && exit 2)
	@$(PYTHON_BIN) scripts/af_rules.py --new-rule "$(ID)"

type-check: ## Run type checker (local)
	@echo -e "$(BLUE)Running type checker...$(NC)"
	@$(UV_RUN) pyright
	@$(UV_RUN) pyright --project pyright-contracts.json

security: ## Run security tooling locally via uv
	@echo -e "$(BLUE)Running security checks...$(NC)"
	@set -eu; audit_requirements=$$(mktemp); trap 'rm -f "$$audit_requirements"' EXIT; \
		uv export --locked --all-groups --no-emit-project --no-hashes --output-file "$$audit_requirements"; \
		$(UV_RUN) pip-audit --strict --no-deps --disable-pip --format json --requirement "$$audit_requirements"
	@$(UV_RUN) bandit -r . -x './tests,./migrations,./.venv' --severity-level high --confidence-level high \
		-f json -o bandit-report.json

# Database commands
db-setup: ## Set up local PostgreSQL database (non-Docker)
	@echo -e "$(BLUE)Setting up local PostgreSQL database...$(NC)"
	@bash scripts/local-postgres-setup.sh

db-migrate: ## Run database migrations (main database)
	@echo -e "$(BLUE)Running database migrations...$(NC)"
	@$(PYTHON_BIN) scripts/db_migrate.py

db-migrate-all: ## Run tenant-aware migrations for configured tenant databases
	@echo -e "$(BLUE)Running tenant-aware migrations...$(NC)"
	@$(PYTHON_BIN) scripts/migrate_tenants.py

db-migrate-docker: sugarbun-source ## Run database migrations inside Docker (all databases)
	@echo -e "$(BLUE)Running database migrations in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@sleep 3
	@$(DOCKER_COMPOSE) --profile database --profile migrate run --rm db-migrate

db-migrate-main-docker: sugarbun-source ## Run migrations on main database only (Docker)
	@echo -e "$(BLUE)Running main database migrations in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@$(DOCKER_COMPOSE) --profile development run --rm -e DATABASE_URL=$(DOCKER_DATABASE_URL) agentflow-dev uv run --locked python scripts/db_migrate.py

db-check: ## Verify database setup and health
	@echo -e "$(BLUE)Checking database setup...$(NC)"
	@$(PYTHON_BIN) scripts/check_database.py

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
	@$(ALEMBIC_CMD) current

db-history: ## Show migration history
	@echo -e "$(BLUE)Migration history:$(NC)"
	@$(ALEMBIC_CMD) history --verbose

db-heads: ## Show migration heads (detect conflicts)
	@echo -e "$(BLUE)Checking migration heads...$(NC)"
	@$(ALEMBIC_CMD) heads || echo -e "$(RED)Error checking heads$(NC)"
	@HEAD_COUNT=$$($(ALEMBIC_CMD) heads 2>/dev/null | grep -c "^[a-f0-9]" || echo "0"); \
	if [ "$$HEAD_COUNT" -gt 1 ]; then \
		echo -e "$(RED)❌ Multiple heads detected! Migration conflict exists.$(NC)"; \
		echo -e "$(YELLOW)Run: uv run alembic merge -m 'merge heads' <rev1> <rev2>$(NC)"; \
	elif [ "$$HEAD_COUNT" -eq 1 ]; then \
		echo -e "$(GREEN)✓ Single head - no conflicts$(NC)"; \
	fi

db-autogenerate-check: ## Report schema drift without creating or applying a migration
	@$(PYTHON_BIN) scripts/check_alembic_autogenerate.py

db-upgrade: ## Upgrade database to latest migration
	@echo -e "$(BLUE)Upgrading database to latest migration...$(NC)"
	@$(ALEMBIC_CMD) upgrade head

db-downgrade: ## Development only: step a local database back one migration (deployed databases never downgrade; FORCE=1 for frozen history)
	@echo -e "$(YELLOW)⚠️  Downgrading database by one migration...$(NC)"
	@$(PYTHON_BIN) scripts/db_downgrade.py $(if $(FORCE),--force,)

db-new-migration: ## Create new migration with numbered revision ID (usage: make db-new-migration MSG="...")
	@echo -e "$(BLUE)Creating a new migration...$(NC)"
	@test -n "$(MSG)" || (echo -e "$(RED)MSG is required. Example: make db-new-migration MSG=\"add artifacts table\"$(NC)" && exit 1)
	@$(PYTHON_BIN) scripts/new_migration.py "$(MSG)"

db-seed: ## Seed database with development data
	@echo -e "$(BLUE)Seeding database with development data...$(NC)"
	@$(PYTHON_BIN) scripts/seed-dev-data.py

# Code-defined system catalog convergence
sync-code: ## Sync the complete code-defined system catalog to the current tenant DB
	@echo -e "$(BLUE)Syncing code-defined system catalog...$(NC)"
	@$(PYTHON_BIN) scripts/sync_system_catalog.py

sync-code-docker: sugarbun-source ## Sync the complete code-defined system catalog inside Docker
	@echo -e "$(BLUE)Syncing code-defined system catalog in Docker...$(NC)"
	@$(DOCKER_COMPOSE) --profile database up -d postgres
	@$(DOCKER_COMPOSE) --profile development run --rm -e DATABASE_URL=$(DOCKER_DATABASE_URL) agentflow-dev uv run --locked python scripts/sync_system_catalog.py

redis-shell: ## Access Redis shell
	@echo -e "$(BLUE)Accessing Redis shell...$(NC)"
	@$(DOCKER_COMPOSE) exec redis redis-cli

# S3 commands
local-s3-start: ## Start persistent local S3-compatible storage on localhost:4566
	@$(DOCKER_COMPOSE) --profile local-s3 up -d --wait localstack

local-s3-stop: ## Stop local S3-compatible storage without deleting its volume
	@$(DOCKER_COMPOSE) --profile local-s3 stop localstack

s3-create-bucket: ## Create and harden the tenant S3 bucket (usage: make s3-create-bucket TENANT=acme S3_ENDPOINT_URL=http://localhost:4569)
	@echo -e "$(BLUE)Provisioning tenant S3 bucket...$(NC)"
	@test -n "$(TENANT)" || (echo -e "$(RED)TENANT is required. Example: make s3-create-bucket TENANT=acme$(NC)" && exit 1)
	@TENANT='$(TENANT)' S3_ENDPOINT_URL='$(S3_ENDPOINT_URL)' $(PYTHON_BIN) -c "import asyncio, os; from framework.storage.s3_service import S3Service; svc = S3Service(os.environ['TENANT']); print('bucket=' + svc.bucket_name); print('endpoint_url=' + (svc.endpoint_url or '')); created = asyncio.run(svc.ensure_bucket_provisioned()); print('created=' + str(created))"

# Monitoring and debugging
monitor: ## Monitor resource usage
	@echo -e "$(BLUE)Monitoring container resource usage...$(NC)"
	@docker stats agentflow-server agentflow-dev agentflow-redis agentflow-postgres 2>/dev/null || echo -e "$(YELLOW)No containers running$(NC)"

health: ## Check service health
	@echo -e "$(BLUE)Checking service health...$(NC)"
	@curl -s -f http://localhost:8000/health > /dev/null && echo -e "$(GREEN)✅ Production (8000): Live$(NC)" || echo -e "$(YELLOW)⚠️  Production (8000): Not running$(NC)"
	@curl -s -f http://localhost:8000/ready > /dev/null && echo -e "$(GREEN)✅ Production (8000): Ready$(NC)" || echo -e "$(YELLOW)⚠️  Production (8000): Not ready$(NC)"
	@curl -s -f http://localhost:8001/health > /dev/null && echo -e "$(GREEN)✅ Development (8001): Live$(NC)" || echo -e "$(YELLOW)⚠️  Development (8001): Not running$(NC)"
	@curl -s -f http://localhost:8001/ready > /dev/null && echo -e "$(GREEN)✅ Development (8001): Ready$(NC)" || echo -e "$(YELLOW)⚠️  Development (8001): Not ready$(NC)"

doctor: ## Diagnose local deployment prerequisites and probes
	@$(PYTHON_BIN) scripts/doctor.py --base-url "$(DOCTOR_BASE_URL)"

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
	@$(MAKE) db-migrate-all
	@$(MAKE) start
	@$(MAKE) health
	@echo -e "$(GREEN)✅ Deployment complete!$(NC)"

# Show useful URLs
urls: ## Show application URLs
	@echo -e "$(BLUE)AgentFlow URLs:$(NC)"
	@echo -e "Production:   $(GREEN)http://localhost:8000$(NC)"
	@echo -e "Development:  $(GREEN)http://localhost:8001$(NC)"
	@echo -e "PostgreSQL:   $(GREEN)postgresql://postgres:postgres@localhost:5432/agentflow$(NC)"
	@echo -e "Redis:        $(GREEN)redis://localhost:6379$(NC)"
	@echo -e "Liveness:     $(GREEN)curl http://localhost:8000/health$(NC)"
	@echo -e "Readiness:    $(GREEN)curl http://localhost:8000/ready$(NC)"

SDK_GEN_DIR := .scratch/sdk-generation
SDK_SCHEMA := contracts/openapi/agentflow.openapi.json
DOCS_SITE_SCHEMA := docs-site/openapi.json

.PHONY: sdk-schema sdk-schema-check cli-build cli-pack
sdk-schema: ## Export bare Core's public v1 API for SDK generation and docs-site
	AGENTFLOW_EXTENSION_MODULES='' AGENTFLOW_ALLOW_NO_DATABASE=true PYTHONPATH=. \
		$(PYTHON_BIN) scripts/export_openapi.py $(SDK_SCHEMA) --path-prefix /api/v1
	@if [ "$(SDK_SCHEMA)" = "contracts/openapi/agentflow.openapi.json" ]; then \
		cp $(SDK_SCHEMA) $(DOCS_SITE_SCHEMA); \
	fi

sdk-schema-check: ## Fail if the committed public API spec differs from bare Core or docs-site
	@mkdir -p $(SDK_GEN_DIR)
	@$(MAKE) sdk-schema SDK_SCHEMA=$(SDK_GEN_DIR)/candidate.openapi.json
	@diff -u $(SDK_SCHEMA) $(SDK_GEN_DIR)/candidate.openapi.json
	@test ! -L $(DOCS_SITE_SCHEMA) && cmp -s $(SDK_SCHEMA) $(DOCS_SITE_SCHEMA) || \
		{ echo "$(DOCS_SITE_SCHEMA) is out of sync with $(SDK_SCHEMA). Run make sdk-schema."; exit 1; }

SDK_TS := packages/sdk-ts
SDK_PY := packages/sdk-python
SDK_ARTIFACTS := $(CURDIR)/.scratch/packages
SDK_GEN_BIN := scripts/sdk/generator/node_modules/.bin

.PHONY: sdk-gen sdk-gen-ts sdk-gen-python sdk-typescript-client sdk-python-client sdk-generated-check
sdk-gen: sdk-gen-ts sdk-gen-python ## Refresh spec and both checked-in clients
sdk-gen-ts: sdk-schema
	$(MAKE) sdk-typescript-client
sdk-gen-python: sdk-schema
	$(MAKE) sdk-python-client

sdk-typescript-client: ## Regenerate the Fetch client from the reviewed spec
	npm --prefix scripts/sdk/generator ci --no-fund --no-audit
	node scripts/sdk/generator/generate.mjs $(SDK_SCHEMA) $(SDK_TS)/src/generated
	$(SDK_GEN_BIN)/tsc --project $(SDK_TS)/tsconfig.generated.json --noEmit

sdk-python-client: ## Regenerate Python models and sync and async clients
	bash scripts/sdk/generator/generate-python.sh $(SDK_SCHEMA)

sdk-generated-check: sdk-typescript-client sdk-python-client ## Detect edited, deleted or untracked generated files
	@git diff --exit-code HEAD -- $(SDK_TS)/src/generated $(SDK_PY)/src/agentflow/generated
	@test -z "$$(git ls-files --others --exclude-standard -- $(SDK_TS)/src/generated $(SDK_PY)/src/agentflow/generated)" || \
		{ echo "Commit the newly generated SDK files."; exit 1; }

.PHONY: release-npm
release-npm: ## Start the public SDK and CLI release from main under the core tag
	@gh workflow run client-packages.yml --repo esconsulting-io/agentflow --ref main -f publish_npm=true
	@echo "Release requested. Follow the Client packages workflow at https://github.com/esconsulting-io/agentflow/actions/workflows/client-packages.yml"

.PHONY: cli-setup sdk-ts-build cli-test cli-run cli-pack sdk-ts-pack sdk-python-build sdk-python-test sdk-ts-test cli-pack-test
cli-setup: ## Install the CLI and local SDK from the root lockfile
	npm ci --no-audit --no-fund
sdk-ts-build: ## Build the generated SDK for ESM and CommonJS
	npm run build --workspace @es-agentflow/sdk
cli-build: sdk-ts-build ## Build the CLI against the local TypeScript SDK
	npm run build --workspace @es-agentflow/cli
cli-run: ARGS ?= --help
cli-run: cli-build ## Run the local CLI (ARGS="agents list")
	node cli/dist/cli.js $(ARGS)
cli-test: cli-build ## Exercise the CLI in isolated profiles against a local HTTP fixture
	node --test cli/test/*.test.mjs
sdk-ts-test: sdk-ts-build ## Test the TypeScript SDK
	npm test --workspace @es-agentflow/sdk
sdk-python-test: ## Test the generated Python clients
	cd $(SDK_PY) && $(UV_RUN) pytest tests/unit
sdk-python-build: ## Build the Python wheel and sdist
	cd $(SDK_PY) && uv build --out-dir $(SDK_ARTIFACTS)
sdk-ts-pack: sdk-ts-build ## Pack the local TypeScript SDK
	mkdir -p $(SDK_ARTIFACTS)
	npm pack --workspace @es-agentflow/sdk --pack-destination $(SDK_ARTIFACTS)
cli-pack: cli-build ## Pack the local CLI
	mkdir -p $(SDK_ARTIFACTS)
	npm pack --workspace @es-agentflow/cli --pack-destination $(SDK_ARTIFACTS)
cli-pack-test: cli-pack sdk-ts-pack ## Install and exercise the two npm archives together
	bash scripts/sdk/test-npm-packages.sh $(SDK_ARTIFACTS)

.PHONY: sdk-core-test sdk-python-pack-test
sdk-core-test: sdk-ts-pack sdk-python-build ## Exercise both generated clients against local bare Core
	bash scripts/sdk/test-core-clients.sh
sdk-python-pack-test: sdk-python-build ## Install the wheel outside the checkout and exercise sync and async requests
	bash scripts/sdk/test-python-package.sh $(SDK_ARTIFACTS)
