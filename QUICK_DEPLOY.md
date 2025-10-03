# Quick Deploy to Fly.io

## ⚡ Immediate Deployment (< 5 minutes)

The Docker image has been optimized to be under 2GB for fast deployment.

### Step 1: Deploy Now

```bash
fly deploy -a agentflow
```

This uses the optimized standard Dockerfile that:
- ✅ All ML/modeling frameworks removed for smaller size
- ✅ Includes full API functionality
- ✅ Works with OpenAI and LiteLLM APIs
- ✅ Document processing and data analysis capabilities

### Step 2: Set Required Secrets

```bash
fly secrets set OPENAI_API_KEY=sk-... -a agentflow
```

### Step 3: Access Your App

```bash
# Open in browser
fly open -a agentflow

# Or visit directly
https://agentflow.fly.dev
```

## 📊 What's Included

### ✅ Full Functionality
- FastAPI server & all API endpoints
- OpenAI & LiteLLM integration (multiple LLM providers)
- Document processing (PDF, DOCX, PPTX, Excel, HTML)
- Database connectivity (PostgreSQL, DuckDB)
- Salesforce & Snowflake integrations
- Google Drive integration
- Knowledge base management
- Text splitting and chunking
- BM25 search ranking
- Health checks & monitoring
- Comprehensive logging

### ✅ Removed for Optimization
- PyTorch/TensorFlow (not needed - using API-based models)
- ChromaDB (not needed - using PostgreSQL with PGVector)
- FAISS vector search (not needed - using PGVector)
- Sentence transformers (not needed - using OpenAI embeddings)
- FlashRank (not needed - using BM25)

## 🔧 Adding ML Features Later

After deployment, you can add ML features:

### Option 1: Use External APIs
```python
# Use OpenAI for embeddings instead of local models
from openai import OpenAI
client = OpenAI()
response = client.embeddings.create(
    model="text-embedding-3-small",
    input="Your text here"
)
```

### Option 2: Install at Runtime
```bash
# SSH into deployed app
fly ssh console -a agentflow

# Install ML packages (will persist in volume)
pip install sentence-transformers torch chromadb
```

### Option 3: Progressive Enhancement
Deploy multiple versions:
1. `agentflow` - Core API (current)
2. `agentflow-ml` - Separate ML worker
3. `agentflow-db` - Database with PGVector

## 🚨 If Deployment Still Fails

### Ultra-Emergency Mode

1. Use the simplest possible Dockerfile:
```dockerfile
FROM python:3.11-slim
RUN pip install fastapi uvicorn openai
COPY . /app
WORKDIR /app
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

2. Or use Fly's auto-detection:
```bash
fly launch --now
```

## 📝 Verification

```bash
# Check deployment status
fly status -a agentflow

# View logs
fly logs -a agentflow

# Test health endpoint
curl https://agentflow.fly.dev/health

# Check image size on server
fly ssh console -a agentflow -C "df -h"
```

## 🎯 Next Steps

1. **Test core API** functionality
2. **Add database** if needed: `./fly-postgres-setup.sh`
3. **Enable ML features** progressively
4. **Scale up** when ready: `fly scale vm dedicated-cpu-1x -a agentflow`

## 💡 Tips

- The app will work with reduced ML capabilities
- OpenAI API handles most AI tasks
- Add heavy dependencies only when needed
- Use persistent volumes for model caching
- Consider microservices for ML workloads
