"""
Centralized batch processing service for LLM operations.
"""

import asyncio
import json
from typing import Any, Callable
from framework.cancellation import OperationCancelled
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class BatchLLMService:
    """
    General-purpose batch processing service for LLM operations.
    
    Simple interface: provide items and prompts, get results.
    """
    
    def __init__(self, llm_service):
        """
        Initialize with LLM service.
        
        Args:
            llm_service: The LiteLLM service instance
        """
        self.llm_service = llm_service
    
    async def process_batch(
        self,
        items: list[Any],
        build_messages: Callable[[Any], list[dict]],
        model: str,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        max_concurrent: int = 10,
        tenant_id: str | None = None,
        cancellation_token: asyncio.Event | None = None,
    ) -> list[dict]:
        """
        Process a batch of items through the LLM.
        
        Args:
            items: List of items to process
            build_messages: Function that takes an item and returns messages list
            model: Model to use
            temperature: Temperature setting
            max_tokens: Max tokens for response
            response_format: Optional response format (e.g., JSON schema)
            max_concurrent: Max concurrent LLM calls
            tenant_id: Tenant ID for multi-tenant support
        
        Returns:
            List of results with structure:
            [
                {"success": True, "result": <parsed_result>, "error": None},
                {"success": False, "result": None, "error": "error message"},
                ...
            ]
        """
        if not items:
            return []
        if cancellation_token and cancellation_token.is_set():
            raise OperationCancelled("batch")
        
        # Build message sets for all items
        message_sets = []
        for item in items:
            if cancellation_token and cancellation_token.is_set():
                raise OperationCancelled("batch")
            try:
                messages = build_messages(item)
                message_sets.append(messages)
            except Exception as e:
                logger.error(f"Failed to build messages for item: {e}")
                # Add empty messages to maintain index alignment
                message_sets.append([{"role": "user", "content": "Error: Failed to build prompt"}])
        
        # Process with LLM service create_batch_completion
        llm_results = await self.llm_service.create_batch_completion(
            message_sets=message_sets,
            model=model,
            temperature=temperature,
            max_concurrent=max_concurrent,
            stream=False,
            response_format=response_format,
            max_tokens=max_tokens,
            tenant_id=tenant_id,
            cancellation_token=cancellation_token,
        )
        
        # Format results
        results = []
        for item, llm_result in zip(items, llm_results):
            if not llm_result.get("success"):
                results.append({
                    "success": False,
                    "result": None,
                    "error": llm_result.get("error", "Unknown error")
                })
                continue
            
            content = llm_result.get("content")
            
            # Parse JSON if response_format was used
            if response_format and content:
                try:
                    if isinstance(content, str):
                        # Clean up potential markdown formatting
                        content = content.strip()
                        if content.startswith("```json"):
                            start = content.find("{")
                            end = content.rfind("}") + 1
                            if end > start:
                                content = content[start:end]
                        elif content.startswith("```"):
                            lines = content.split("\n")
                            content = "\n".join([l for l in lines if not l.strip().startswith("```")])
                        
                        # Parse JSON
                        content = json.loads(content)
                except json.JSONDecodeError as e:
                    logger.warning(f"Failed to parse JSON response: {e}")
                    results.append({
                        "success": False,
                        "result": None,
                        "error": f"Invalid JSON response: {e}"
                    })
                    continue
            
            results.append({
                "success": True,
                "result": content,
                "error": None
            })
        
        return results


__all__ = ["BatchLLMService"]
