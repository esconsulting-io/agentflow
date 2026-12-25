#!/usr/bin/env python3
"""Run a real-provider KB enrichment and metadata-filter diagnostic.

Prerequisites: OPENAI_API_KEY, TENANT and network access to OpenAI. The probe uses a
temporary knowledge base and removes all local fixtures on exit.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import tenant_asyncpg_connection
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.kb_config import KnowledgeBaseSettings
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.vectordb.reads import sample_chunk_metadata
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.tenant_models.tenant_llm_service import install_model_resolution
from agentflow_core.utils.service_registry import ServiceRegistry

_CATEGORIES = ["Sales", "Support", "Billing", "Product"]
_URGENCIES = ["Critical", "High", "Normal", "Low"]
_SENTIMENTS = ["positive", "negative", "neutral"]


async def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY is required")

    ServiceRegistry.clear()
    ServiceRegistry.register("llm_service", LiteLLMService())
    try:
        with tempfile.TemporaryDirectory(prefix="agentflow-kb-enrichment-") as temp_dir:
            fixture_dir = Path(temp_dir)
            support_path = fixture_dir / "support.txt"
            sales_path = fixture_dir / "sales.txt"
            support_path.write_text(
                "Customer cannot access an account and has an urgent payment deadline tomorrow.",
                encoding="utf-8",
            )
            sales_path.write_text(
                "A prospective customer is pleased with the demo and requests enterprise pricing.",
                encoding="utf-8",
            )

            settings = KnowledgeBaseSettings.model_validate(
                {
                    "source_paths": [str(support_path), str(sales_path)],
                    "embedding_model": DEFAULT_EMBEDDING_MODEL,
                    "enrichment_schema": {
                        "fields": [
                            {
                                "name": "category",
                                "type": "category",
                                "categories": _CATEGORIES,
                                "category_mode": "single",
                                "required": True,
                            },
                            {
                                "name": "urgency",
                                "type": "category",
                                "categories": _URGENCIES,
                                "category_mode": "single",
                                "required": True,
                            },
                            {"name": "sentiment", "type": "sentiment", "required": True},
                            {
                                "name": "has_deadline",
                                "type": "boolean",
                                "prompt": "Does this document mention a deadline?",
                            },
                        ]
                    },
                }
            )
            kb = KnowledgeBase(
                "manual_kb_enrichment",
                "Disposable real-provider enrichment diagnostic",
                tenant=os.environ["TENANT"],
                settings=settings,
            )
            await kb.save_to_database()
            await kb.initialize()
            await kb.build_or_load()
            async with tenant_asyncpg_connection() as conn:
                samples = await sample_chunk_metadata(conn, kb_ids=[kb.id], denied_resource_ids=[], sample_size=100)
            documents = samples[kb.id]
            assert len(documents) == 2, f"Expected two documents, got {len(documents)}"
            for metadata in documents:
                assert metadata.get("category") in _CATEGORIES
                assert metadata.get("urgency") in _URGENCIES
                assert metadata.get("sentiment") in _SENTIMENTS
                assert isinstance(metadata.get("has_deadline"), bool)
                assert metadata.get("source_file")

            print("PASS KB enrichment: all documents have schema-valid metadata")
    finally:
        kb_registry.clear()
        ServiceRegistry.clear()


if __name__ == "__main__":
    install_model_resolution()
    asyncio.run(main())
