#!/bin/bash
# =============================================================================
# Fly.io Deployment Script for AgentFlow
# Complete deployment automation with environment setup
# =============================================================================

set -e

# Color codes for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Configuration
APP_NAME="${FLY_APP_NAME:-agentflow}"
DB_APP_NAME="${FLY_DB_APP_NAME:-agentflow-db}"
REGION="${FLY_REGION:-iad}"
DEPLOY_ENV="${DEPLOY_ENV:-production}"

# Function to print colored output
print_status() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Header
echo ""
echo "========================================="
echo "   AgentFlow Deployment to Fly.io"
echo "========================================="
echo ""

# Check prerequisites
print_status "Checking prerequisites..."

if ! command -v fly &> /dev/null; then
    print_error "fly CLI is not installed. Please install it from https://fly.io/docs/hands-on/install-flyctl/"
    exit 1
fi

if ! command -v git &> /dev/null; then
    print_error "git is not installed. Please install git first."
    exit 1
fi

# Check authentication
if ! fly auth whoami &> /dev/null; then
    print_error "You are not authenticated with fly.io. Please run 'fly auth login' first."
    exit 1
fi

print_success "Prerequisites check passed!"

# Function to check if app exists
app_exists() {
    fly apps list | grep -q "^$1\s" 2>/dev/null
}

# Function to check if secret exists
secret_exists() {
    fly secrets list -a "$1" | grep -q "^$2\s" 2>/dev/null
}

# Step 1: Create or verify main application
echo ""
print_status "Setting up main application: $APP_NAME"

if app_exists "$APP_NAME"; then
    print_warning "App $APP_NAME already exists. Skipping creation."
else
    print_status "Creating new app: $APP_NAME"
    fly apps create "$APP_NAME" --region "$REGION"
    print_success "App created successfully!"
fi

# Step 2: Create volume for persistent storage
print_status "Setting up persistent volume..."

if fly volumes list -a "$APP_NAME" | grep -q "agentflow_data"; then
    print_warning "Volume 'agentflow_data' already exists. Skipping creation."
else
    print_status "Creating volume 'agentflow_data'..."
    fly volumes create agentflow_data \
        --app "$APP_NAME" \
        --region "$REGION" \
        --size 20
    print_success "Volume created successfully!"
fi

# Step 3: Database setup check
echo ""
print_status "Checking database setup..."

if app_exists "$DB_APP_NAME"; then
    print_success "Database $DB_APP_NAME exists."

    # Check if database is attached
    if fly postgres list -a "$APP_NAME" 2>/dev/null | grep -q "$DB_APP_NAME"; then
        print_success "Database is already attached to $APP_NAME"
    else
        print_status "Attaching database to application..."
        fly postgres attach "$DB_APP_NAME" -a "$APP_NAME"
        print_success "Database attached successfully!"
    fi
else
    print_warning "Database $DB_APP_NAME does not exist."
    print_warning "Please run ./fly-postgres-setup.sh first to create the database."
    read -p "Do you want to continue without database? (y/N): " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
fi

# Step 4: Set up environment variables and secrets
echo ""
print_status "Setting up environment variables and secrets..."

# Function to safely set secrets
set_secret() {
    local key=$1
    local prompt_text=$2
    local is_optional=${3:-false}

    if secret_exists "$APP_NAME" "$key"; then
        print_warning "$key is already set. Skipping."
    else
        if [ -n "${!key}" ]; then
            # Use environment variable if set
            fly secrets set "$key=${!key}" -a "$APP_NAME"
            print_success "$key set from environment variable"
        else
            # Prompt user for value
            echo -n "$prompt_text"
            if [ "$is_optional" = true ]; then
                echo -n " (optional, press Enter to skip): "
            else
                echo -n ": "
            fi
            read -s secret_value
            echo

            if [ -n "$secret_value" ]; then
                fly secrets set "$key=$secret_value" -a "$APP_NAME"
                print_success "$key set successfully"
            elif [ "$is_optional" = false ]; then
                print_error "$key is required but not provided"
                exit 1
            else
                print_warning "$key skipped (optional)"
            fi
        fi
    fi
}

# Required secrets
print_status "Setting required secrets..."
set_secret "OPENAI_API_KEY" "Enter OpenAI API key"

# Optional secrets
print_status "Setting optional secrets..."
set_secret "SALESFORCE_USERNAME" "Enter Salesforce username" true
set_secret "SALESFORCE_PASSWORD" "Enter Salesforce password" true
set_secret "SALESFORCE_SECURITY_TOKEN" "Enter Salesforce security token" true
set_secret "SALESFORCE_DOMAIN" "Enter Salesforce domain (default: login)" true
set_secret "SNOWFLAKE_ACCOUNT" "Enter Snowflake account" true
set_secret "SNOWFLAKE_USER" "Enter Snowflake user" true
set_secret "SNOWFLAKE_PASSWORD" "Enter Snowflake password" true
set_secret "SNOWFLAKE_WAREHOUSE" "Enter Snowflake warehouse" true
set_secret "SNOWFLAKE_DATABASE" "Enter Snowflake database" true
set_secret "SNOWFLAKE_SCHEMA" "Enter Snowflake schema" true

# Set non-secret environment variables
print_status "Setting environment variables..."

fly secrets set \
    ENVIRONMENT="$DEPLOY_ENV" \
    LOG_LEVEL="INFO" \
    -a "$APP_NAME" 2>/dev/null || true

# Step 5: Build and deploy
echo ""
print_status "Building and deploying application..."

# Create deployment configuration
print_status "Preparing deployment configuration..."

# Check if fly.toml exists and update app name if needed
if [ -f fly.toml ]; then
    # Backup original
    cp fly.toml fly.toml.backup

    # Update app name in fly.toml
    if [[ "$OSTYPE" == "darwin"* ]]; then
        # macOS
        sed -i '' "s/^app = .*/app = \"$APP_NAME\"/" fly.toml
    else
        # Linux
        sed -i "s/^app = .*/app = \"$APP_NAME\"/" fly.toml
    fi

    print_success "Updated fly.toml with app name: $APP_NAME"
else
    print_error "fly.toml not found. Please ensure fly.toml exists in the current directory."
    exit 1
fi

# Deploy the application
print_status "Deploying to Fly.io..."

if fly deploy -a "$APP_NAME" --dockerfile Dockerfile.fly; then
    print_success "Deployment successful!"
else
    print_error "Deployment failed. Check the logs above for details."
    exit 1
fi

# Step 6: Verify deployment
echo ""
print_status "Verifying deployment..."

# Wait for app to be ready
sleep 10

# Check app status
if fly status -a "$APP_NAME" | grep -q "running"; then
    print_success "Application is running!"
else
    print_warning "Application may not be fully ready yet. Check status with: fly status -a $APP_NAME"
fi

# Get app URL
APP_URL=$(fly info -a "$APP_NAME" -j | python3 -c "import sys, json; print(json.load(sys.stdin)['Hostname'])" 2>/dev/null || echo "$APP_NAME.fly.dev")

# Test health endpoint
print_status "Testing health endpoint..."
if curl -s -o /dev/null -w "%{http_code}" "https://$APP_URL/health" | grep -q "200"; then
    print_success "Health check passed!"
else
    print_warning "Health check did not return 200. The app may still be starting up."
fi

# Final summary
echo ""
echo "========================================="
echo "   Deployment Summary"
echo "========================================="
echo ""
print_success "AgentFlow has been deployed to Fly.io!"
echo ""
echo "Application Details:"
echo "  Name: $APP_NAME"
echo "  URL: https://$APP_URL"
echo "  Region: $REGION"
echo "  Environment: $DEPLOY_ENV"
echo ""
echo "Useful Commands:"
echo "  View logs:        fly logs -a $APP_NAME"
echo "  Check status:     fly status -a $APP_NAME"
echo "  SSH into app:     fly ssh console -a $APP_NAME"
echo "  Open in browser:  fly open -a $APP_NAME"
echo "  Scale app:        fly scale count 2 -a $APP_NAME"
echo "  View secrets:     fly secrets list -a $APP_NAME"
echo ""
echo "API Documentation:"
echo "  Swagger UI:  https://$APP_URL/docs"
echo "  ReDoc:       https://$APP_URL/redoc"
echo ""
echo "========================================="

# Restore original fly.toml if backed up
if [ -f fly.toml.backup ]; then
    print_status "Restoring original fly.toml..."
    mv fly.toml.backup fly.toml
fi

print_success "Deployment script completed!"
