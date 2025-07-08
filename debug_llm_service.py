#!/usr/bin/env python3
"""
Debug LLM Service Auto-Initialization
"""

import os
import sys

# Add current directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load environment variables
try:
    from dotenv import load_dotenv
    load_dotenv()
    print("✅ Environment variables loaded")
except ImportError:
    print("⚠️  python-dotenv not installed")

# Check API key
api_key = os.getenv('OPENAI_API_KEY')
print(f"🔑 OpenAI API key available: {api_key is not None}")
if api_key:
    print(f"   Key starts with: {api_key[:10]}...")

# Import framework components
from framework.agents.agent import Agent
from framework.services import ServiceRegistry
from framework.llm.llm_service import LLMService, OpenAICompletionService

print("\n🔍 Step-by-step LLM service debugging:")

# Step 1: Check if service is already registered
print("\n1️⃣  Checking ServiceRegistry:")
has_service = ServiceRegistry.has('llm_service')
print(f"   ServiceRegistry.has('llm_service'): {has_service}")

# Step 2: Try to get service from registry
print("\n2️⃣  Trying to get service from registry:")
try:
    service = ServiceRegistry.get('llm_service', LLMService)
    print(f"   ✅ Service found in registry: {type(service).__name__}")
except ValueError as e:
    print(f"   ❌ Service not in registry: {e}")

# Step 3: Create agent
print("\n3️⃣  Creating agent:")
agent = Agent(name="DebugAgent", description="Agent for debugging LLM service")
print(f"   ✅ Agent created: {agent.name}")

# Step 4: Check if agent has explicit LLM service
print("\n4️⃣  Checking agent's explicit LLM service:")
has_explicit = agent._llm_service is not None
print(f"   Agent has explicit LLM service: {has_explicit}")

# Step 5: Try to access agent's LLM service (this should trigger auto-init)
print("\n5️⃣  Accessing agent's LLM service (should trigger auto-init):")
try:
    llm_service = agent.llm_service
    print(f"   ✅ LLM service accessed: {type(llm_service).__name__}")
    
    # Check if it's now in registry
    has_service_after = ServiceRegistry.has('llm_service')
    print(f"   ServiceRegistry.has('llm_service') after access: {has_service_after}")
    
except Exception as e:
    print(f"   ❌ Failed to access LLM service: {e}")
    import traceback
    traceback.print_exc()

# Step 6: Test manual auto-initialization
print("\n6️⃣  Testing manual auto-initialization:")
try:
    manual_service = agent._auto_initialize_llm_service()
    print(f"   ✅ Manual auto-init successful: {type(manual_service).__name__}")
except Exception as e:
    print(f"   ❌ Manual auto-init failed: {e}")
    import traceback
    traceback.print_exc()

print("\n🎯 Debug complete!") 