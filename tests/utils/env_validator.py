#!/usr/bin/env python3
"""
Environment Validator for AgentFlow Tests

This module provides centralized validation of environment variables required
for real API testing. It catches missing API keys early and provides clear
error messages to prevent hours of debugging.

Usage:
    from tests.utils.env_validator import validate_real_api_environment
    
    # At the start of any test that needs real APIs
    validate_real_api_environment()
"""

import os
import sys
from typing import List, Optional
from dotenv import load_dotenv

class EnvironmentValidationError(Exception):
    """Raised when required environment variables are missing or invalid."""
    pass

def ensure_dotenv_loaded():
    """Ensure .env file is loaded - call this at the start of every test file."""
    load_dotenv()

def validate_openai_api_key() -> str:
    """Validate OpenAI API key is present and correctly formatted."""
    api_key = os.getenv('OPENAI_API_KEY')
    
    if not api_key:
        raise EnvironmentValidationError(
            "❌ OPENAI_API_KEY environment variable is required for real API tests.\n"
            "   Set it in your .env file: OPENAI_API_KEY=sk-proj-...\n"
            "   Or export it: export OPENAI_API_KEY=sk-proj-..."
        )
    
    if not api_key.startswith('sk-'):
        raise EnvironmentValidationError(
            f"❌ OPENAI_API_KEY appears to be invalid: {api_key[:10]}...\n"
            "   OpenAI API keys should start with 'sk-'\n"
            "   Check your .env file for typos"
        )
    
    return api_key

def validate_perplexity_api_key() -> Optional[str]:
    """Validate Perplexity API key if present."""
    api_key = os.getenv('PERPLEXITY_API_KEY')
    
    if api_key and not api_key.startswith('pplx-'):
        raise EnvironmentValidationError(
            f"❌ PERPLEXITY_API_KEY appears to be invalid: {api_key[:10]}...\n"
            "   Perplexity API keys should start with 'pplx-'\n"
            "   Check your .env file for typos"
        )
    
    return api_key

def validate_server_available(retries: int = 3, retry_delay: float = 2.0) -> bool:
    """Check if the backend server is running on localhost:8000 with retry logic."""
    try:
        import httpx
        import asyncio
        import time
        
        async def check_server():
            for attempt in range(retries):
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        response = await client.get('http://localhost:8000/health')
                        return response.status_code == 200
                except Exception as e:
                    if attempt < retries - 1:
                        print(f"⏳ Server check attempt {attempt + 1} failed, retrying in {retry_delay}s...")
                        await asyncio.sleep(retry_delay)
                    else:
                        print(f"❌ Server check failed after {retries} attempts: {e}")
                        return False
            return False
        
        return asyncio.run(check_server())
    except ImportError:
        # If httpx not available, assume server checks will happen elsewhere
        print("⚠️  httpx not available, skipping server validation")
        return True

def validate_real_api_environment(require_server: bool = False, server_optional: bool = True) -> None:
    """
    Validate all required environment variables for real API testing.
    
    Args:
        require_server: If True, validates that the backend server is running
        server_optional: If True, server validation failure is a warning, not an error
    
    Raises:
        EnvironmentValidationError: If any required environment variables are missing
    """
    errors = []
    warnings = []
    
    # Always ensure .env is loaded first
    ensure_dotenv_loaded()
    
    # Validate OpenAI API key
    try:
        openai_key = validate_openai_api_key()
        print(f"✅ OpenAI API key validated: {openai_key[:10]}...")
    except EnvironmentValidationError as e:
        errors.append(str(e))
    
    # Validate Perplexity API key (optional)
    try:
        perplexity_key = validate_perplexity_api_key()
        if perplexity_key:
            print(f"✅ Perplexity API key validated: {perplexity_key[:10]}...")
        else:
            print("⚠️  Perplexity API key not found (optional)")
    except EnvironmentValidationError as e:
        errors.append(str(e))
    
    # Validate server if required
    if require_server:
        if validate_server_available():
            print("✅ Backend server is running on localhost:8000")
        else:
            server_error = (
                "❌ Backend server is not running on localhost:8000\n"
                "   Start it with: python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload"
            )
            if server_optional:
                warnings.append(server_error)
            else:
                errors.append(server_error)
    
    # If any errors, raise with all details
    if errors:
        error_message = (
            "🚨 ENVIRONMENT VALIDATION FAILED\n"
            "================================================================================\n"
            "\n".join(errors) + "\n"
            "================================================================================\n"
            "❌ Cannot proceed with real API testing until environment is properly configured.\n"
            "   Check your .env file and ensure all required API keys are set.\n"
            "   This validation prevents hours of debugging later!"
        )
        raise EnvironmentValidationError(error_message)
    
    # Print warnings if any
    if warnings:
        print("\n⚠️  WARNINGS:")
        for warning in warnings:
            print(warning)
        print("📝 Tests may proceed but server-dependent functionality could fail\n")
    
    print("🎉 Environment validation passed - ready for real API testing!")

def print_environment_status():
    """Print current environment status for debugging."""
    print("\n🔍 Environment Status:")
    print("=" * 50)
    
    # Check .env file exists
    env_file = os.path.join(os.getcwd(), '.env')
    if os.path.exists(env_file):
        print(f"✅ .env file found: {env_file}")
    else:
        print(f"❌ .env file not found: {env_file}")
    
    # Check API keys
    openai_key = os.getenv('OPENAI_API_KEY')
    if openai_key:
        print(f"✅ OPENAI_API_KEY: {openai_key[:10]}... ({len(openai_key)} chars)")
    else:
        print("❌ OPENAI_API_KEY: Not set")
    
    perplexity_key = os.getenv('PERPLEXITY_API_KEY')
    if perplexity_key:
        print(f"✅ PERPLEXITY_API_KEY: {perplexity_key[:10]}... ({len(perplexity_key)} chars)")
    else:
        print("⚠️  PERPLEXITY_API_KEY: Not set")
    
    print("=" * 50) 