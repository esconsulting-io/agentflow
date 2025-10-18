#!/bin/bash
# Script to check Docker image size before deployment

set -e

echo "========================================="
echo "   Fly.io Docker Image Size Check"
echo "========================================="

# Build the Docker image locally
echo "Building Docker image locally to check size..."
docker build -f Dockerfile.fly -t agentflow-test:latest .

# Get image size
SIZE=$(docker images agentflow-test:latest --format "{{.Size}}")
SIZE_MB=$(docker inspect agentflow-test:latest | jq '.[0].Size' | awk '{print int($1/1024/1024)}')

echo ""
echo "Docker Image Size: $SIZE"
echo "Size in MB: ${SIZE_MB}MB"

# Check if size is acceptable
if [ "$SIZE_MB" -gt 8000 ]; then
    echo ""
    echo "❌ WARNING: Image size exceeds 8GB limit!"
    echo "The image is too large for Fly.io deployment."
    echo ""
    echo "Suggestions to reduce size:"
    echo "1. Remove unnecessary dependencies"
    echo "2. Use --no-cache-dir with pip install"
    echo "3. Clear apt cache after installing packages"
    echo "4. Use multi-stage builds effectively"
    echo "5. Consider using Alpine Linux base image"
    exit 1
else
    echo ""
    echo "✅ Image size is within limits (< 8GB)"
    echo "Safe to deploy to Fly.io"
fi

# Optional: Show package sizes
echo ""
echo "Checking largest packages in image..."
docker run --rm agentflow-test:latest sh -c "pip list --format=freeze | xargs pip show | grep -E '^(Name:|Location:)' | paste -d ' ' - - | awk '{print \$2, \$4}' | while read name loc; do du -sh \"\$loc/\$name\"* 2>/dev/null | head -1; done | sort -rh | head -10"

echo ""
echo "========================================="
