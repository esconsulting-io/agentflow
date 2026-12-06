#!/bin/bash

# =============================================================================
# AgentFlow Docker Quick Start Script
# =============================================================================

set -e  # Exit on any error

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Configuration
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
ENV_FILE="$PROJECT_DIR/.env"
ENV_EXAMPLE="$PROJECT_DIR/.env.sample"
COMPOSE_CMD=()

# Agent Configuration
export MAIN_AGENT_NAME="MainAgent"

# Performance/Scaling Configuration
export HOST="0.0.0.0"

# Functions
print_header() {
    echo -e "\n${BLUE}==============================================================================${NC}"
    echo -e "${BLUE}🚀 AgentFlow Docker Quick Start${NC}"
    echo -e "${BLUE}==============================================================================${NC}\n"
}

print_success() {
    echo -e "${GREEN}✅ $1${NC}"
}

print_warning() {
    echo -e "${YELLOW}⚠️  $1${NC}"
}

print_error() {
    echo -e "${RED}❌ $1${NC}"
}

print_info() {
    echo -e "${BLUE}ℹ️  $1${NC}"
}

check_prerequisites() {
    print_info "Checking prerequisites..."

    # Check Docker
    if ! command -v docker &> /dev/null; then
        print_error "Docker is not installed. Please install Docker first."
        exit 1
    fi

    # Check Docker Compose v2 first, then legacy docker-compose.
    if docker compose version &> /dev/null; then
        COMPOSE_CMD=(docker compose)
    elif command -v docker-compose &> /dev/null; then
        COMPOSE_CMD=(docker-compose)
    else
        print_error "Docker Compose is not installed. Please install Docker Desktop or the compose plugin first."
        exit 1
    fi

    # Check Docker daemon
    if ! docker info &> /dev/null; then
        print_error "Docker daemon is not running. Please start Docker first."
        exit 1
    fi

    print_success "All prerequisites met"
}

create_env_file() {
    # "start" writes production-safe auth; "dev" opts into the local auth bypass.
    local mode="${1:-start}"
    local dev_auth_bypass=false
    if [[ "$mode" == "dev" ]]; then
        dev_auth_bypass=true
    fi
    if [[ ! -f "$ENV_FILE" ]]; then
        print_info "Creating environment file..."

        # Create basic .env file
        cat > "$ENV_FILE" << EOF
# =============================================================================
# AgentFlow Environment Configuration
# =============================================================================

# REQUIRED: set at least one LLM provider key. Chat runs only on models whose
# provider key is set here.
OPENAI_API_KEY=your_openai_api_key_here
# ANTHROPIC_API_KEY=
# GEMINI_API_KEY=
# XAI_API_KEY=

# Optional: platform default for OpenRouter chat models
# OPENROUTER_API_KEY=sk-or-v1-...
# OPENROUTER_API_BASE=https://openrouter.ai/api/v1
# OR_SITE_URL=https://app.example.com
# OR_APP_NAME=YourApp

# Application Settings
LOG_LEVEL=INFO
PORT=8000

# Database Settings (Docker-local defaults)
DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
AGENTFLOW_ALLOW_NO_DATABASE=false
POSTGRES_DB=agentflow
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
TENANT=agentflow
TENANT_NAMES=agentflow
PREWARM_TENANTS=agentflow

# Redis Settings
REDIS_HOST=redis
REDIS_PORT=6379

# Security Settings
ENVIRONMENT=development
# true lets requests without a bearer token act as DEV_USER_ID; it also needs LOCAL_DEVELOPMENT=true.
DEV_AUTH_BYPASS=$dev_auth_bypass
DEV_TENANT_NAME=agentflow
DEV_USER_ID=local-dev
# Master key for tenant secrets saved through the API (64 hex characters)
ENCRYPTION_KEY=$(openssl rand -hex 32)

# Performance Settings
WORKERS=1
MAX_MEMORY_MB=4096
EOF

        print_success "Environment file created at $ENV_FILE"
        print_warning "IMPORTANT: Please edit $ENV_FILE and set at least one LLM provider key (${LLM_PROVIDER_KEY_NAMES[*]})"
    else
        print_info "Environment file already exists"
    fi
}

LLM_PROVIDER_KEY_NAMES=(OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY XAI_API_KEY OPENROUTER_API_KEY)

# True when an uncommented line of the env file sets $1 to true/1/yes.
env_file_enables() {
    grep -Eiq "^[[:space:]]*$1[[:space:]]*=[[:space:]]*[\"']?(true|1|yes)[\"']?[[:space:]]*$" "$ENV_FILE"
}

# `start` is the production entrypoint: refuse the local auth bypass unless the operator opted in.
check_production_auth() {
    if [[ ! -f "$ENV_FILE" ]] || ! env_file_enables DEV_AUTH_BYPASS; then
        return 0
    fi
    if [[ "${LOCAL_DEVELOPMENT:-}" =~ ^(true|1|yes)$ ]] || env_file_enables LOCAL_DEVELOPMENT; then
        print_warning "DEV_AUTH_BYPASS=true with LOCAL_DEVELOPMENT=true: unauthenticated requests act as DEV_USER_ID. Local use only."
        return 0
    fi
    print_error "$ENV_FILE sets DEV_AUTH_BYPASS=true, which production mode refuses."
    print_info "Set DEV_AUTH_BYPASS=false and configure authentication, use 'make dev' for local work,"
    print_info "or opt in explicitly for a local stack: LOCAL_DEVELOPMENT=true make start"
    exit 1
}

check_llm_provider_key() {
    if [[ -f "$ENV_FILE" ]]; then
        # A key counts only when an uncommented line sets it to a real value:
        # placeholders (`your_..._here`, `xxx`), empty values and empty quoted
        # values do not count.
        local name
        for name in "${LLM_PROVIDER_KEY_NAMES[@]}"; do
            if grep -Eq "^[[:space:]]*${name}=" "$ENV_FILE" \
                && ! grep -Eq "^[[:space:]]*${name}=[\"']?(your_[a-z_]+_here|xxx)?[\"']?[[:space:]]*$" "$ENV_FILE"; then
                print_success "LLM provider key configured ($name)"
                return
            fi
        done
        print_error "Please edit $ENV_FILE and set at least one LLM provider key: ${LLM_PROVIDER_KEY_NAMES[*]}"
        exit 1
    fi
}

show_usage() {
    echo "Usage: $0 [COMMAND] [OPTIONS]"
    echo ""
    echo "Commands:"
    echo "  start           Start production environment (default)"
    echo "  dev             Start development environment"
    echo "  stop            Stop all services"
    echo "  logs            Show application logs"
    echo "  status          Show service status"
    echo "  build           Build Docker images"
    echo "  clean           Clean up containers and volumes"
    echo "  help            Show this help message"
    echo ""
    echo "Options:"
    echo "  --with-db       Include PostgreSQL database for development"
    echo "  --no-reload     Disable uvicorn hot reload (recommended for eval runs)"
    echo "  --without-db    Do not start the bundled PostgreSQL database"
    echo "  --with-proxy    Include Nginx reverse proxy"
    echo "  --detach        Run in background (default for start)"
    echo "  --follow        Follow logs (for logs command)"
    echo ""
    echo "Examples:"
    echo "  $0 start                    # Start production environment with database"
    echo "  $0 dev                      # Start development environment"
    echo "  $0 start --without-db       # Start with an external database"
    echo "  $0 logs --follow            # Follow application logs"
    echo "  $0 clean                    # Clean up everything"
}

start_production() {
    local profiles="--profile database"
    local services="agentflow redis postgres"
    local extra_args="$1"

    print_info "Starting AgentFlow in production mode..."
    print_info "Including PostgreSQL database"

    if [[ "$extra_args" == *"--without-db"* ]]; then
        profiles=""
        services="agentflow redis"
        print_info "Using external database configuration"
    fi

    if [[ "$extra_args" == *"--with-proxy"* ]]; then
        profiles="$profiles --profile production --profile proxy"
        print_info "Including Nginx reverse proxy"
    fi

    cd "$PROJECT_DIR"
    "${COMPOSE_CMD[@]}" $profiles up -d $services

    print_success "AgentFlow started successfully!"
    print_info "Application URL: http://localhost:8000"
    print_info "Liveness: curl http://localhost:8000/health"
    print_info "Readiness: curl http://localhost:8000/ready"

    if [[ "$extra_args" != *"--without-db"* ]]; then
        print_info "Database URL: postgresql://postgres:postgres@localhost:5432/agentflow"
    fi
}

start_development() {
    local profiles="--profile development"
    local services="agentflow-dev redis"
    local extra_args="$1"

    if [[ "$extra_args" == *"--no-reload"* ]]; then
        export UVICORN_RELOAD=false
    fi

    print_info "Starting AgentFlow in development mode..."

    if [[ "$extra_args" == *"--with-db"* ]]; then
        profiles="$profiles --profile database"
        services="$services postgres"
        print_info "Including PostgreSQL database"
    fi

    cd "$PROJECT_DIR"
    "${COMPOSE_CMD[@]}" $profiles up -d $services

    print_success "AgentFlow development environment started!"
    print_info "Development URL: http://localhost:8001"
    print_info "Liveness: curl http://localhost:8001/health"
    print_info "Readiness: curl http://localhost:8001/ready"
    if [[ "${UVICORN_RELOAD:-true}" == "false" ]]; then
        print_info "Hot reload disabled — safe for long eval replays (make dev-db-eval)"
    else
        print_info "Hot reload enabled - code changes will automatically restart the server"
        print_warning "For eval runs, prefer: make dev-db-eval  (hot reload kills in-flight replays)"
    fi
}

stop_services() {
    print_info "Stopping all AgentFlow services..."

    cd "$PROJECT_DIR"
    "${COMPOSE_CMD[@]}" down

    print_success "All services stopped"
}

show_logs() {
    local extra_args="$1"

    cd "$PROJECT_DIR"

    if [[ "$extra_args" == *"--follow"* ]]; then
        print_info "Following application logs (Press Ctrl+C to exit)..."
        "${COMPOSE_CMD[@]}" logs -f agentflow agentflow-dev
    else
        print_info "Showing recent application logs..."
        "${COMPOSE_CMD[@]}" logs --tail=50 agentflow agentflow-dev
    fi
}

show_status() {
    print_info "AgentFlow service status:"

    cd "$PROJECT_DIR"
    "${COMPOSE_CMD[@]}" ps

    echo ""
    print_info "Health checks:"

    # Check if production service is running
    if "${COMPOSE_CMD[@]}" ps | grep -q "agentflow-server.*Up"; then
        if curl -s -f http://localhost:8000/health > /dev/null 2>&1; then
            print_success "Production service (port 8000): Live"
        else
            print_warning "Production service (port 8000): Not live"
        fi
        if curl -s -f http://localhost:8000/ready > /dev/null 2>&1; then
            print_success "Production service (port 8000): Ready"
        else
            print_warning "Production service (port 8000): Not ready"
        fi
    fi

    # Check if dev service is running
    if "${COMPOSE_CMD[@]}" ps | grep -q "agentflow-dev.*Up"; then
        if curl -s -f http://localhost:8001/health > /dev/null 2>&1; then
            print_success "Development service (port 8001): Live"
        else
            print_warning "Development service (port 8001): Not live"
        fi
        if curl -s -f http://localhost:8001/ready > /dev/null 2>&1; then
            print_success "Development service (port 8001): Ready"
        else
            print_warning "Development service (port 8001): Not ready"
        fi
    fi
}

build_images() {
    print_info "Building Docker images..."

    cd "$PROJECT_DIR"
    "${COMPOSE_CMD[@]}" build --no-cache

    print_success "Docker images built successfully"
}

clean_up() {
    print_warning "This will remove all AgentFlow containers and volumes. Are you sure? (y/N)"
    read -r response

    if [[ "$response" =~ ^[Yy]$ ]]; then
        print_info "Cleaning up AgentFlow environment..."

        cd "$PROJECT_DIR"
        "${COMPOSE_CMD[@]}" down -v --remove-orphans
        docker system prune -f

        print_success "Cleanup completed"
    else
        print_info "Cleanup cancelled"
    fi
}

# Main script
main() {
    print_header

    # Parse command
    COMMAND="${1:-start}"
    EXTRA_ARGS="${*:2}"

    case "$COMMAND" in
        "start")
            check_prerequisites
            create_env_file start
            check_production_auth
            check_llm_provider_key
            start_production "$EXTRA_ARGS"
            ;;
        "dev"|"development")
            check_prerequisites
            create_env_file dev
            check_llm_provider_key
            start_development "$EXTRA_ARGS"
            ;;
        "stop")
            check_prerequisites
            stop_services
            ;;
        "logs")
            check_prerequisites
            show_logs "$EXTRA_ARGS"
            ;;
        "status")
            check_prerequisites
            show_status
            ;;
        "build")
            check_prerequisites
            build_images
            ;;
        "clean")
            check_prerequisites
            clean_up
            ;;
        "help"|"--help"|"-h")
            show_usage
            ;;
        *)
            print_error "Unknown command: $COMMAND"
            echo ""
            show_usage
            exit 1
            ;;
    esac
}

# Run main unless sourced (tests source this file to call its functions).
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
