#!/usr/bin/env python3
"""
XAI Grok Integration Test

Quick test to validate XAI Grok works with AgentFlow + LiteLLM.
Run this after adding XAI_API_KEY to your .env file.
"""

import asyncio
import os
import sys
from pathlib import Path

# Add the current directory to path
sys.path.append(str(Path(__file__).parent))

async def test_xai_grok():
    """Test XAI Grok integration."""
    print("🤖 Testing XAI Grok Integration")
    print("=" * 40)
    
    # Check API key
    xai_key = os.getenv("XAI_API_KEY")
    if not xai_key:
        print("❌ XAI_API_KEY not found in environment")
        print("   Please add XAI_API_KEY=your_key_here to your .env file")
        print("   Get your key from: https://console.x.ai/")
        return False
    
    print(f"✅ XAI_API_KEY found: {xai_key[:8]}...")
    print()
    
    # Test direct LiteLLM service
    try:
        from framework.llm.litellm_service import LiteLLMService
        
        print("🧪 Testing XAI Grok via LiteLLM...")
        service = LiteLLMService(
            default_model="xai/grok-beta",
            enable_fallbacks=False,
            request_timeout=60
        )
        
        # Test simple completion
        response = await service.create_chat_completion(
            messages=[{
                "role": "user", 
                "content": "Hello Grok! Please respond with exactly: 'Greetings from XAI Grok!'"
            }],
            model="xai/grok-beta",
            temperature=0.1,
            stream=False
        )
        
        if hasattr(response, 'choices') and response.choices:
            content = response.choices[0].message.content
            print(f"✅ Grok Response: {content}")
        else:
            print("❌ Invalid response format")
            return False
        
        # Test streaming
        print("\n🌊 Testing streaming...")
        stream_content = ""
        async for chunk in await service.create_chat_completion(
            messages=[{
                "role": "user",
                "content": "Count from 1 to 5, separated by commas"
            }],
            model="xai/grok-beta", 
            temperature=0.1,
            stream=True
        ):
            if hasattr(chunk, 'choices') and chunk.choices:
                delta = chunk.choices[0].delta
                if hasattr(delta, 'content') and delta.content:
                    stream_content += delta.content
        
        if stream_content.strip():
            print(f"✅ Streaming works: {stream_content}")
        else:
            print("⚠️  Streaming: No content received")
        
        # Test usage stats
        stats = service.get_usage_stats()
        print(f"\n📊 Usage Stats:")
        print(f"   Requests: {stats['total_requests']}")
        print(f"   Model: {stats['default_model']}")
        
        return True
        
    except Exception as e:
        print(f"❌ Error testing Grok: {e}")
        return False

async def test_with_fallback():
    """Test Grok with OpenAI fallback."""
    print("\n\n🔄 Testing Grok with OpenAI Fallback")
    print("=" * 40)
    
    if not os.getenv("OPENAI_API_KEY"):
        print("⚠️  Skipping fallback test - OPENAI_API_KEY not found")
        return
    
    try:
        from framework.llm.litellm_service import LiteLLMService
        
        service = LiteLLMService(
            default_model="xai/grok-beta",
            fallback_models=["openai/gpt-3.5-turbo"],
            enable_fallbacks=True,
            request_timeout=30
        )
        
        response = await service.create_chat_completion(
            messages=[{
                "role": "user",
                "content": "What's 2+2? Answer in exactly 3 words."
            }],
            model="xai/grok-beta",
            temperature=0.1,
            stream=False
        )
        
        if hasattr(response, 'choices') and response.choices:
            content = response.choices[0].message.content
            print(f"✅ Fallback setup works: {content}")
        else:
            print("❌ Fallback test failed")
        
    except Exception as e:
        print(f"❌ Fallback test error: {e}")

async def main():
    """Run XAI Grok tests."""
    print("🚀 XAI Grok Integration Test")
    print("   Testing Grok with AgentFlow + LiteLLM")
    print()
    
    # Check LiteLLM installation
    try:
        import litellm
        print("✅ LiteLLM is installed")
    except ImportError:
        print("❌ LiteLLM not installed")
        return
    
    # Run tests
    try:
        success = await test_xai_grok()
        
        if success:
            await test_with_fallback()
            
            print("\n\n🎉 XAI Grok Integration Successful!")
            print("✅ Grok is working with your AgentFlow framework")
            print("\n💡 To use Grok as your primary model, add to .env:")
            print("   LLM_PROVIDER=litellm")
            print("   LITELLM_DEFAULT_MODEL=xai/grok-beta")
        else:
            print("\n❌ Grok integration failed")
            print("   Check your XAI_API_KEY and try again")
        
    except KeyboardInterrupt:
        print("\n\n⏹️  Test interrupted")
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(main()) 