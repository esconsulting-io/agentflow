# Multi-Provider LLM Integration Guide

AgentFlow now supports **100+ LLM providers** through LiteLLM integration, allowing you to seamlessly switch between OpenAI, Anthropic, Google, Azure, AWS Bedrock, local models, and many more.

## 🚀 **Quick Start**

### **1. Install LiteLLM**
```bash
# In your AgentFlow directory with virtual environment activated
pip install litellm
```

### **2. Configure Environment Variables**
```bash
# Choose your LLM provider
export LLM_PROVIDER=litellm

# Primary model (LiteLLM format: provider/model)
export LITELLM_DEFAULT_MODEL=openai/gpt-4o

# Optional: Fallback models for resilience
export LITELLM_FALLBACK_MODELS="anthropic/claude-3-5-sonnet-20241022,openai/gpt-3.5-turbo"

# Optional: Enable automatic fallbacks
export LITELLM_ENABLE_FALLBACKS=true

# Optional: Request timeout (seconds)
export LITELLM_TIMEOUT=60
```

### **3. Set Provider API Keys**
```bash
# For OpenAI models
export OPENAI_API_KEY=your_openai_api_key

# For Anthropic models  
export ANTHROPIC_API_KEY=your_anthropic_api_key

# For Google models
export GOOGLE_API_KEY=your_google_api_key

# For Azure OpenAI
export AZURE_API_KEY=your_azure_api_key
export AZURE_API_BASE=https://your-resource.openai.azure.com/

# For AWS Bedrock
export AWS_ACCESS_KEY_ID=your_aws_access_key
export AWS_SECRET_ACCESS_KEY=your_aws_secret_key
export AWS_REGION=us-east-1

# Add more as needed...
```

### **4. Start AgentFlow**
```bash
# AgentFlow will automatically use LiteLLM
cd agent-server && python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

## 🌟 **Supported Providers & Models**

### **🏢 Major Cloud Providers**

| Provider | Format | Example Models | API Key Required |
|----------|--------|----------------|------------------|
| **OpenAI** | `openai/model` | `openai/gpt-4o`, `openai/gpt-3.5-turbo` | `OPENAI_API_KEY` |
| **Anthropic** | `anthropic/model` | `anthropic/claude-3-5-sonnet-20241022` | `ANTHROPIC_API_KEY` |
| **Google** | `gemini/model` | `gemini/gemini-pro`, `gemini/gemini-pro-vision` | `GOOGLE_API_KEY` |
| **Azure OpenAI** | `azure/model` | `azure/gpt-4`, `azure/gpt-35-turbo` | `AZURE_API_KEY` + `AZURE_API_BASE` |
| **AWS Bedrock** | `bedrock/model` | `bedrock/anthropic.claude-v2`, `bedrock/ai21.j2-ultra` | AWS credentials |
| **Cohere** | `cohere/model` | `cohere/command-r-plus` | `COHERE_API_KEY` |
| **Together AI** | `together_ai/model` | `together_ai/llama-2-70b-chat` | `TOGETHER_API_KEY` |
| **Groq** | `groq/model` | `groq/llama2-70b-4096` | `GROQ_API_KEY` |

### **🏠 Local & Self-Hosted**

| Provider | Format | Example Models | Setup Required |
|----------|--------|----------------|----------------|
| **Ollama** | `ollama/model` | `ollama/llama2`, `ollama/codellama` | Local Ollama server |
| **vLLM** | `hosted_vllm/model` | `hosted_vllm/your-model` | vLLM server |
| **Local OpenAI** | `openai/model` | Any model name | Local OpenAI-compatible server |

## 💡 **Usage Examples**

### **Example 1: Multi-Provider Fallback Strategy**
```bash
# Primary: Latest GPT-4, Fallback: Claude, Emergency: GPT-3.5
export LITELLM_DEFAULT_MODEL=openai/gpt-4o
export LITELLM_FALLBACK_MODELS="anthropic/claude-3-5-sonnet-20241022,openai/gpt-3.5-turbo"
export LITELLM_ENABLE_FALLBACKS=true
```

### **Example 2: Cost-Optimized Setup**
```bash
# Primary: Cost-effective GPT-3.5, Fallback: Groq for speed
export LITELLM_DEFAULT_MODEL=openai/gpt-3.5-turbo
export LITELLM_FALLBACK_MODELS="groq/llama2-70b-4096"
```

### **Example 3: Local-First with Cloud Backup**
```bash
# Primary: Local Ollama, Fallback: Cloud when needed
export LITELLM_DEFAULT_MODEL=ollama/llama2
export LITELLM_FALLBACK_MODELS="openai/gpt-3.5-turbo"
```

### **Example 4: Enterprise Multi-Cloud**
```bash
# Primary: Azure (enterprise compliance), Fallback: AWS Bedrock
export LITELLM_DEFAULT_MODEL=azure/gpt-4
export LITELLM_FALLBACK_MODELS="bedrock/anthropic.claude-v2"
```

## 🔧 **Advanced Configuration**

### **Model-Specific Overrides**
You can override models on a per-agent basis:

```python
# In your agent code
agent = MasterAgent(
    name="MyAgent",
    llm_config={
        "model": "anthropic/claude-3-5-sonnet-20241022",  # Override default
        "temperature": 0.3
    }
)
```

### **Runtime Provider Switching**
```python
from core.startup import switch_llm_provider

# Switch to different provider at runtime
await switch_llm_provider("litellm")

# Update environment for new models
os.environ["LITELLM_DEFAULT_MODEL"] = "anthropic/claude-3-5-sonnet-20241022"
await switch_llm_provider("litellm")
```

### **Custom LiteLLM Configuration**
```python
# Direct LiteLLM service creation with custom config
from framework.llm.litellm_service import LiteLLMService

llm_service = LiteLLMService(
    default_model="openai/gpt-4o",
    fallback_models=["anthropic/claude-3-5-sonnet-20241022", "groq/llama2-70b-4096"],
    enable_fallbacks=True,
    request_timeout=120,
    enable_token_counting=True,
    enable_cost_tracking=True
)
```

## 📊 **Cost Optimization Strategies**

### **Tiered Model Strategy**
```bash
# Route different tasks to appropriate models
# Simple tasks → GPT-3.5 (cheap)
# Complex tasks → GPT-4 (powerful)
# Code tasks → Code-specialized models

export LITELLM_DEFAULT_MODEL=openai/gpt-3.5-turbo
export LITELLM_FALLBACK_MODELS="openai/gpt-4o,anthropic/claude-3-5-sonnet-20241022"
```

### **Provider Cost Comparison**
| Use Case | Recommended | Alternative | Notes |
|----------|-------------|-------------|-------|
| **High Volume Chat** | `groq/llama2-70b-4096` | `openai/gpt-3.5-turbo` | Groq = very fast & cheap |
| **Complex Reasoning** | `openai/gpt-4o` | `anthropic/claude-3-5-sonnet-20241022` | Both excellent quality |
| **Code Generation** | `anthropic/claude-3-5-sonnet-20241022` | `openai/gpt-4o` | Claude excellent at code |
| **Local/Offline** | `ollama/codellama` | `ollama/llama2` | No API costs |

## 🛠️ **Local Model Setup**

### **Ollama Setup**
```bash
# Install Ollama
curl -fsSL https://ollama.ai/install.sh | sh

# Pull models
ollama pull llama2
ollama pull codellama
ollama pull mistral

# Configure AgentFlow
export LITELLM_DEFAULT_MODEL=ollama/llama2
export LLM_PROVIDER=litellm
```

### **vLLM Setup**
```bash
# Start vLLM server
python -m vllm.entrypoints.openai.api_server \
    --model microsoft/DialoGPT-medium \
    --port 8000

# Configure AgentFlow  
export LITELLM_DEFAULT_MODEL=hosted_vllm/microsoft/DialoGPT-medium
export HOSTED_VLLM_API_BASE=http://localhost:8000
```

## 🔍 **Testing & Validation**

### **Test Script**
```python
# test_multi_provider.py
import asyncio
import os
from framework.llm.litellm_service import LiteLLMService

async def test_providers():
    providers = [
        "openai/gpt-3.5-turbo",
        "anthropic/claude-3-5-sonnet-20241022", 
        "groq/llama2-70b-4096",
        "ollama/llama2"  # If Ollama is running
    ]
    
    for model in providers:
        try:
            service = LiteLLMService(default_model=model)
            response = await service.create_chat_completion(
                messages=[{"role": "user", "content": "Hello! Say hi back."}],
                model=model,
                temperature=0.7,
                stream=False
            )
            print(f"✅ {model}: {response.choices[0].message.content[:50]}...")
        except Exception as e:
            print(f"❌ {model}: {e}")

if __name__ == "__main__":
    asyncio.run(test_providers())
```

## 🚨 **Troubleshooting**

### **Common Issues**

1. **"LiteLLM not installed"**
   ```bash
   pip install litellm
   ```

2. **"Missing API key" warnings**
   ```bash
   # Set the required API key for your provider
   export OPENAI_API_KEY=your_key_here
   ```

3. **Model not found**
   ```bash
   # Check model name format: provider/model
   export LITELLM_DEFAULT_MODEL=openai/gpt-4o  # ✅ Correct
   # Not: LITELLM_DEFAULT_MODEL=gpt-4o        # ❌ Wrong
   ```

4. **Ollama connection failed**
   ```bash
   # Ensure Ollama is running
   ollama serve
   
   # Check model is pulled
   ollama list
   ```

### **Debug Mode**
```bash
# Enable verbose logging
export LITELLM_LOG=DEBUG
```

## 🔄 **Migration from OpenAI-Only**

### **Zero-Downtime Migration**
```bash
# 1. Keep current setup working
export LLM_PROVIDER=openai  # Current setup

# 2. Install LiteLLM  
pip install litellm

# 3. Switch to LiteLLM with OpenAI models (no behavior change)
export LLM_PROVIDER=litellm
export LITELLM_DEFAULT_MODEL=openai/gpt-4o

# 4. Gradually add other providers
export LITELLM_FALLBACK_MODELS="anthropic/claude-3-5-sonnet-20241022"
```

## 🎯 **Production Best Practices**

### **1. Fallback Strategy**
```bash
# Always configure fallbacks for production
export LITELLM_ENABLE_FALLBACKS=true
export LITELLM_FALLBACK_MODELS="provider2/model,provider3/model"
```

### **2. Monitoring**
```python
# Get usage statistics
llm_service = ServiceRegistry.get('llm_service')
stats = llm_service.get_usage_stats()
print(f"Total cost: ${stats['total_cost']:.2f}")
print(f"Total tokens: {stats['total_tokens']}")
```

### **3. Rate Limiting**
```bash
# Configure timeouts
export LITELLM_TIMEOUT=120  # 2 minutes max
```

### **4. Cost Controls**
- Monitor usage with `get_usage_stats()`
- Use cheaper models for simple tasks
- Implement usage alerts
- Consider local models for high-volume scenarios

## 🚀 **Next Steps**

1. **Start with OpenAI-compatible setup** for easy migration
2. **Add one provider at a time** to test compatibility  
3. **Configure fallbacks** for resilience
4. **Monitor costs and performance** to optimize
5. **Explore local models** for cost savings

---

**💡 Pro Tip**: Use different models for different agent types:
- **Data Analysis Agent**: `anthropic/claude-3-5-sonnet-20241022` (excellent at code)
- **Chat Agent**: `openai/gpt-3.5-turbo` (fast and cost-effective)  
- **Research Agent**: `openai/gpt-4o` (best reasoning)
- **Local Development**: `ollama/llama2` (no API costs)

Your AgentFlow framework now supports the entire LLM ecosystem! 🌟 