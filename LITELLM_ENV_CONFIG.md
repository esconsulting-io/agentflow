# LiteLLM Environment Configuration

**Add these variables to your `.env` file to enable multi-provider LLM support.**

## 🚀 Quick Setup for XAI Grok + OpenAI

Add these lines to your `.env` file:

```bash
# LiteLLM Multi-Provider Configuration
LLM_PROVIDER=litellm
# Note: Default model is set in config/settings.py (openai/gpt-4o)
# Only override fallbacks and timeout settings here
LITELLM_FALLBACK_MODELS=xai/grok-beta,openai/gpt-3.5-turbo
LITELLM_ENABLE_FALLBACKS=true
LITELLM_TIMEOUT=60

# XAI Grok API Key (Get from: https://console.x.ai/)
XAI_API_KEY=your_xai_api_key_here
```

## 📋 Complete .env File Template

Copy and paste this entire configuration into your `.env` file:

```bash
# AgentFlow Environment Configuration
# =================================

# Core OpenAI Configuration (Keep existing)
# -----------------------------------------
OPENAI_API_KEY=your_openai_api_key_here

# LiteLLM Multi-Provider Configuration 
# ====================================

# LLM Provider Selection
LLM_PROVIDER=litellm

# Primary Model Configuration  
# Note: Default model is set in config/settings.py (openai/gpt-4o)
# Environment variables control fallbacks and behavior only

# Fallback Models (High Availability)
# Comma-separated list of backup models if primary fails
LITELLM_FALLBACK_MODELS=xai/grok-beta,openai/gpt-3.5-turbo

# Fallback Configuration
LITELLM_ENABLE_FALLBACKS=true
LITELLM_TIMEOUT=60

# XAI Grok Configuration
# ======================
# Get your API key from: https://console.x.ai/
XAI_API_KEY=your_xai_api_key_here

# Additional Provider API Keys (Add as needed)
# ============================================

# Anthropic Claude
# Get your API key from: https://console.anthropic.com/
# ANTHROPIC_API_KEY=your_anthropic_api_key_here

# Google AI Studio
# Get your API key from: https://makersuite.google.com/app/apikey
# GOOGLE_API_KEY=your_google_api_key_here

# Azure OpenAI
# AZURE_API_KEY=your_azure_api_key_here
# AZURE_API_BASE=https://your-resource.openai.azure.com/

# Groq (Ultra-fast inference)
# Get your API key from: https://console.groq.com/
# GROQ_API_KEY=your_groq_api_key_here

# Together AI
# Get your API key from: https://api.together.xyz/settings/api-keys
# TOGETHER_API_KEY=your_together_api_key_here

# S3 Configuration (Keep existing)
# ================================
AWS_ACCESS_KEY_ID=your_aws_access_key_for_s3
AWS_SECRET_ACCESS_KEY=your_aws_secret_key_for_s3
BUCKET=your_s3_bucket_name
```

## 🎯 Model Selection Examples

**Note:** Primary model is set in `config/settings.py`. These examples show fallback configurations:

### XAI Grok Primary with OpenAI Fallback:
```bash
# In config/settings.py: DEFAULT_AGENT_LLM_MODEL = "xai/grok-beta"
LITELLM_FALLBACK_MODELS=openai/gpt-4o,openai/gpt-3.5-turbo
```

### Claude Primary with Multi-Provider Fallback:
```bash
# In config/settings.py: DEFAULT_AGENT_LLM_MODEL = "anthropic/claude-3-5-sonnet-20241022"
LITELLM_FALLBACK_MODELS=openai/gpt-4o,xai/grok-beta
```

### Cost-Optimized with Fast Fallbacks:
```bash
# In config/settings.py: DEFAULT_AGENT_LLM_MODEL = "openai/gpt-3.5-turbo"
LITELLM_FALLBACK_MODELS=groq/llama2-70b-4096,xai/grok-beta
```

## 🔑 Where to Get API Keys

| Provider | API Key URL | Model Format |
|----------|-------------|--------------|
| **XAI Grok** | https://console.x.ai/ | `xai/grok-beta` |
| **Anthropic** | https://console.anthropic.com/ | `anthropic/claude-3-5-sonnet-20241022` |
| **Google** | https://makersuite.google.com/app/apikey | `gemini/gemini-pro` |
| **Groq** | https://console.groq.com/ | `groq/llama2-70b-4096` |
| **Together AI** | https://api.together.xyz/settings/api-keys | `together_ai/llama-2-70b-chat` |

## ✅ Testing Your Configuration

After updating your `.env` file, test with:

```bash
# Set environment variables
export LLM_PROVIDER=litellm
# Note: Primary model is configured in config/settings.py

# Test the integration
python -c "
import asyncio
from framework.llm.litellm_service import LiteLLMService

async def test():
    service = LiteLLMService()
    response = await service.create_chat_completion(
        messages=[{'role': 'user', 'content': 'Hello from XAI Grok!'}],
        model='xai/grok-beta',
        temperature=0.1,
        stream=False
    )
    print(response.choices[0].message.content)

asyncio.run(test())
"
```

## 🚀 Next Steps

1. **Add XAI API key** to your `.env` file
2. **Set LLM_PROVIDER=litellm** to enable multi-provider support
3. **Choose your primary model** by updating `DEFAULT_AGENT_LLM_MODEL` in `config/settings.py`
4. **Configure fallbacks** for high availability with `LITELLM_FALLBACK_MODELS`
5. **Test the setup** - your agents will work exactly the same!

Your AgentFlow framework will now seamlessly switch between providers based on your configuration. No code changes needed! 🎉 