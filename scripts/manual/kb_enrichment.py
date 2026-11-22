#!/usr/bin/env python3
"""Run a real-provider KB enrichment and metadata-filter diagnostic.

Prerequisites: OPENAI_API_KEY and network access to OpenAI. The probe uses a
temporary FAISS knowledge base and removes all local fixtures on exit.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile

from framework.knowledge import KnowledgeBase, kb_registry
from framework.llm.litellm_service import LiteLLMService
from framework.services import ServiceRegistry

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

            kb = KnowledgeBase(
                name="manual_kb_enrichment",
                description="Disposable real-provider enrichment diagnostic",
                source_paths=[str(support_path), str(sales_path)],
                source_type="file",
                vector_db_type="faiss",
                enrichment_schema={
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
            )
            await kb.save_to_database()
            await kb.initialize()
            await kb.build_or_load()
            documents = await kb.list_documents()
            assert len(documents) == 2, f"Expected two documents, got {len(documents)}"
            for document in documents:
                metadata = document.metadata
                assert metadata.get("category") in _CATEGORIES
                assert metadata.get("urgency") in _URGENCIES
                assert metadata.get("sentiment") in _SENTIMENTS
                assert isinstance(metadata.get("has_deadline"), bool)
                assert metadata.get("source_file")

            selected_category = documents[0].metadata["category"]
            filtered = await kb.list_documents(metadata_filters={"category": selected_category})
            assert filtered, f"Expected at least one {selected_category} document"
            assert all(document.metadata.get("category") == selected_category for document in filtered)
            print(
                "PASS KB enrichment: all documents have schema-valid metadata and "
                f"category filtering returned {len(filtered)} matching document(s)"
            )
    finally:
        kb_registry.clear()
        ServiceRegistry.clear()


if __name__ == "__main__":
    asyncio.run(main())
