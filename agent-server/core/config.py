import os
import logging
import asyncio # Keep asyncio if needed elsewhere, but not for init
from typing import Optional
from dotenv import load_dotenv
from openai import AsyncOpenAI

from framework import BaseAgent, OpenAICompletionService, LLMService

logger = logging.getLogger(__name__)

def create_llm_service() -> LLMService:
    """Loads environment variables and creates the LLM service."""
    load_dotenv()
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        logger.warning("OPENAI_API_KEY not found in environment variables. LLM functionality will be limited.")
    
    # Initialize OpenAI client 
    openai_client = AsyncOpenAI(api_key=api_key)
    logger.info("OpenAI client initialized.")
    
    # Initialize and return the LLM Service
    llm_service = OpenAICompletionService(client=openai_client)
    logger.info("LLM Service initialized.")
    return llm_service

# --- Central Instances (Initialize Directly AGAIN) --- 

# Create the single LLM service instance for the application
llm_service_instance = create_llm_service()

# Create the single master agent instance, injecting the LLM service
master_agent = BaseAgent(name="MasterAgent", llm_service=llm_service_instance)
logger.info(f"Master agent '{master_agent.name}' initialized globally.")

# Remove the async initializer function
# async def initialize_core_components():
#    ...

# Export the necessary instances 
__all__ = ["master_agent", "llm_service_instance"] 