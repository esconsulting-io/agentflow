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
ENV_EXAMPLE="$PROJECT_DIR/.env.example"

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

    # Check Docker Compose
    if ! command -v docker-compose &> /dev/null; then
        print_error "Docker Compose is not installed. Please install Docker Compose first."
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
    if [[ ! -f "$ENV_FILE" ]]; then
        print_info "Creating environment file..."

        # Create basic .env file
        cat > "$ENV_FILE" << EOF
# =============================================================================
# AgentFlow Environment Configuration
# =============================================================================

# REQUIRED: Add your OpenAI API key here
OPENAI_API_KEY=your_openai_api_key_here

# Application Settings
LOG_LEVEL=INFO
PORT=8000

# Database Settings (optional)
POSTGRES_DB=agentflow
POSTGRES_USER=agentflow
POSTGRES_PASSWORD=agentflow123

# Redis Settings
REDIS_HOST=redis
REDIS_PORT=6379

# Security Settings
SECRET_KEY=$(openssl rand -hex 32)

# Performance Settings
WORKERS=1
MAX_MEMORY_MB=4096
EOF

        print_success "Environment file created at $ENV_FILE"
        print_warning "IMPORTANT: Please edit $ENV_FILE and add your OPENAI_API_KEY"
    else
        print_info "Environment file already exists"
    fi
}

check_openai_key() {
    if [[ -f "$ENV_FILE" ]]; then
        if grep -q "your_openai_api_key_here" "$ENV_FILE"; then
            print_error "Please edit $ENV_FILE and set your OPENAI_API_KEY"
            print_info "You can get an API key from: https://platform.openai.com/api-keys"
            exit 1
        fi

        # Check if key is set but empty
        if grep -q "OPENAI_API_KEY=$" "$ENV_FILE"; then
            print_error "OPENAI_API_KEY is empty in $ENV_FILE"
            exit 1
        fi

        print_success "OpenAI API key configured"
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
    echo "  --with-db       Include PostgreSQL database"
    echo "  --with-proxy    Include Nginx reverse proxy"
    echo "  --detach        Run in background (default for start)"
    echo "  --follow        Follow logs (for logs command)"
    echo ""
    echo "Examples:"
    echo "  $0 start                    # Start production environment"
    echo "  $0 dev                      # Start development environment"
    echo "  $0 start --with-db          # Start with database"
    echo "  $0 logs --follow            # Follow application logs"
    echo "  $0 clean                    # Clean up everything"
}

start_production() {
    local profiles=""
    local extra_args="$1"

    print_info "Starting AgentFlow in production mode..."

    if [[ "$extra_args" == *"--with-db"* ]]; then
        profiles="$profiles --profile database"
        print_info "Including PostgreSQL database"
    fi

    if [[ "$extra_args" == *"--with-proxy"* ]]; then
        profiles="$profiles --profile production --profile proxy"
        print_info "Including Nginx reverse proxy"
    fi

    cd "$PROJECT_DIR"
    docker-compose $profiles up -d agentflow redis

    print_success "AgentFlow started successfully!"
    print_info "Application URL: http://localhost:8000"
    print_info "Health check: curl http://localhost:8000/"

    if [[ "$extra_args" == *"--with-db"* ]]; then
        print_info "Database URL: postgresql://agentflow:agentflow123@localhost:5432/agentflow"
    fi
}

start_development() {
    local profiles="--profile development"
    local services="agentflow-dev redis"
    local extra_args="$1"

    print_info "Starting AgentFlow in development mode..."

    if [[ "$extra_args" == *"--with-db"* ]]; then
        profiles="$profiles --profile database"
        services="$services postgres"
        print_info "Including PostgreSQL database"
    fi

    cd "$PROJECT_DIR"
    docker-compose $profiles up -d $services

    print_success "AgentFlow development environment started!"
    print_info "Development URL: http://localhost:8001"
    print_info "Hot reload enabled - code changes will automatically restart the server"
}

stop_services() {
    print_info "Stopping all AgentFlow services..."

    cd "$PROJECT_DIR"
    docker-compose down

    print_success "All services stopped"
}

show_logs() {
    local extra_args="$1"

    cd "$PROJECT_DIR"

    if [[ "$extra_args" == *"--follow"* ]]; then
        print_info "Following application logs (Press Ctrl+C to exit)..."
        docker-compose logs -f agentflow agentflow-dev
    else
        print_info "Showing recent application logs..."
        docker-compose logs --tail=50 agentflow agentflow-dev
    fi
}

show_status() {
    print_info "AgentFlow service status:"

    cd "$PROJECT_DIR"
    docker-compose ps

    echo ""
    print_info "Health checks:"

    # Check if production service is running
    if docker-compose ps | grep -q "agentflow-server.*Up"; then
        if curl -s -f http://localhost:8000/ > /dev/null 2>&1; then
            print_success "Production service (port 8000): Healthy"
        else
            print_warning "Production service (port 8000): Unhealthy"
        fi
    fi

    # Check if dev service is running
    if docker-compose ps | grep -q "agentflow-dev.*Up"; then
        if curl -s -f http://localhost:8001/ > /dev/null 2>&1; then
            print_success "Development service (port 8001): Healthy"
        else
            print_warning "Development service (port 8001): Unhealthy"
        fi
    fi
}

build_images() {
    print_info "Building Docker images..."

    cd "$PROJECT_DIR"
    docker-compose build --no-cache

    print_success "Docker images built successfully"
}

clean_up() {
    print_warning "This will remove all AgentFlow containers and volumes. Are you sure? (y/N)"
    read -r response

    if [[ "$response" =~ ^[Yy]$ ]]; then
        print_info "Cleaning up AgentFlow environment..."

        cd "$PROJECT_DIR"
        docker-compose down -v --remove-orphans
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
            create_env_file
            check_openai_key
            start_production "$EXTRA_ARGS"
            ;;
        "dev"|"development")
            check_prerequisites
            create_env_file
            check_openai_key
            start_development "$EXTRA_ARGS"
            ;;
        "stop")
            stop_services
            ;;
        "logs")
            show_logs "$EXTRA_ARGS"
            ;;
        "status")
            show_status
            ;;
        "build")
            check_prerequisites
            build_images
            ;;
        "clean")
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

# Run main function
main "$@"
