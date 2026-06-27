"""
Integration test for KB enrichment.

Tests that enrichment schema works with knowledge base document ingestion.
"""

import os
import tempfile

import pytest

from framework.knowledge import KnowledgeBase, kb_registry

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
]


@pytest.fixture(scope="function", autouse=True)
def setup_llm_service():
    """Initialize LLM service for tests."""
    if not os.getenv("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY not set")

    from framework.llm.litellm_service import LiteLLMService
    from framework.services import ServiceRegistry

    llm_service = LiteLLMService(default_model="openai/gpt-4o")
    ServiceRegistry.register("llm_service", llm_service)

    yield

    ServiceRegistry.clear()


@pytest.mark.integration
class TestKBEnrichment:
    """Test KB document enrichment integration."""

    async def test_kb_with_enrichment_schema(self):
        """Test that KB enriches documents during ingestion."""
        # Create temp file with test content
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("""
            From: customer@example.com
            Subject: Urgent: Payment Issue

            Hi Support,

            My payment keeps failing when trying to upgrade to Pro.
            This is urgent - I need Pro features for a client demo tomorrow.

            Please help ASAP!

            Thanks,
            Sarah
            """)
            temp_path = f.name

        try:
            # Create KB with enrichment schema
            kb = KnowledgeBase(
                name="test_enriched_kb",
                description="Test KB with enrichment",
                source_paths=[temp_path],
                vector_db_type="faiss",
                enrichment_schema={
                    "fields": [
                        {
                            "name": "category",
                            "type": "category",
                            "categories": ["Sales", "Support", "Billing"],
                            "category_mode": "single",
                        },
                        {
                            "name": "urgency",
                            "type": "category",
                            "categories": ["Critical", "High", "Normal", "Low"],
                            "category_mode": "single",
                        },
                        {"name": "sentiment", "type": "sentiment"},
                    ]
                },
            )

            # Initialize (triggers enrichment during document ingestion)
            await kb.initialize()

            # Search to get documents back
            from framework.knowledge.search_models import SearchParams

            results = await kb.search("payment", params=SearchParams(top_k=5))

            # Verify enrichment worked
            assert len(results) > 0, "Should find documents"

            # Check that enriched metadata is present
            first_doc = results[0]
            assert "category" in first_doc.metadata, "Should have category from enrichment"
            assert "urgency" in first_doc.metadata, "Should have urgency from enrichment"
            assert "sentiment" in first_doc.metadata, "Should have sentiment from enrichment"

            # Verify values make sense
            assert first_doc.metadata["category"] in ["Sales", "Support", "Billing"]
            assert first_doc.metadata["urgency"] in ["Critical", "High", "Normal", "Low"]
            assert first_doc.metadata["sentiment"] in ["positive", "negative", "neutral"]

            # Verify existing file metadata still present
            assert "source_file" in first_doc.metadata
            assert "file_size" in first_doc.metadata
            assert "chunk_index" in first_doc.metadata

            print("\n✅ KB Enrichment Test Passed!")
            print(f"   Category: {first_doc.metadata['category']}")
            print(f"   Urgency: {first_doc.metadata['urgency']}")
            print(f"   Sentiment: {first_doc.metadata['sentiment']}")
            print(f"   File: {first_doc.metadata['source_file']}")

        finally:
            # Cleanup
            os.unlink(temp_path)
            kb_registry.clear()

    async def test_enriched_metadata_preserved(self):
        """Test that enriched metadata is searchable and filterable."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("Customer support request: System login issue needs urgent attention.")
            temp_path = f.name

        try:
            kb = KnowledgeBase(
                name="test_search_kb",
                description="Test enriched search",
                source_paths=[temp_path],
                vector_db_type="faiss",
                enrichment_schema={
                    "fields": [
                        {"name": "category", "type": "category", "categories": ["Sales", "Support"]},
                        {"name": "urgency", "type": "category", "categories": ["High", "Normal"]},
                    ]
                },
            )

            await kb.initialize()

            # Search and verify enriched metadata is in results
            from framework.knowledge.search_models import SearchParams

            results = await kb.search("login", params=SearchParams(top_k=5))

            assert len(results) > 0
            doc = results[0]

            # Verify enriched metadata present
            assert doc.metadata.get("category") == "Support"
            assert doc.metadata.get("urgency") == "High"

            # Verify file metadata also present
            assert "source_file" in doc.metadata
            assert "file_size" in doc.metadata

            print("\n✅ Enriched Metadata Preserved!")
            print(f"   Category: {doc.metadata['category']}")
            print(f"   Urgency: {doc.metadata['urgency']}")

        finally:
            os.unlink(temp_path)
            kb_registry.clear()
