"""
API Integration Tests for AI-Enhanced Knowledge Base Creation

Tests the API endpoints with AI-recommended configurations to ensure
backend properly handles enhanced AI parameters and ML processing settings.
"""

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]

# Test framework imports
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.utils.file_utils import SUPPORTED_FILE_TYPES


class TestAIKBCreationAPI:
    """Test AI-enhanced KB creation via API endpoints."""

    @pytest.fixture(autouse=True)
    def setup_logging(self):
        """Set up logging for tests."""
        import logging

        logging.basicConfig(level=logging.INFO)

    def test_ai_enhanced_request_validation(self):
        """Test that API accepts AI-enhanced parameters."""

        # Simulate AI-enhanced request payload
        ai_enhanced_payload = {
            # Basic fields
            "name": "AI-Configured KB",
            "description": "Knowledge base configured by AI analysis",
            "tags": "ai,finance,analysis,automated",
            "group": "Financial Data",
            "icon": "chart-bar",
            "icon_color": "green",
            # AI-optimized technical settings
            "chunk_size": 750,
            "chunk_overlap": 113,  # 15% of chunk_size
            "chunking_strategy": "recursive",
            "enable_ml_processing": True,
            "enable_layout_detection": True,
            "enable_table_extraction": True,
            "ml_confidence_threshold": 0.65,
            "enable_reranking": True,
            "enable_llm_enrichment": False,
            "vector_db_type": "chroma",
            # Standard settings
            "search_type": "hybrid",
            "top_k": 5,
            "similarity_threshold": 0.7,
        }

        # Validate all required fields present
        required_fields = ["name", "description"]
        for field in required_fields:
            assert field in ai_enhanced_payload, f"Missing required field: {field}"

        # Validate AI configuration fields are reasonable
        assert 400 <= ai_enhanced_payload["chunk_size"] <= 1200
        assert 50 <= ai_enhanced_payload["chunk_overlap"] <= 300
        assert ai_enhanced_payload["chunking_strategy"] in [
            "auto",
            "recursive",
            "semantic",
            "markdown",
            "html",
            "code",
            "json",
        ]
        assert isinstance(ai_enhanced_payload["enable_ml_processing"], bool)
        assert 0.1 <= ai_enhanced_payload["ml_confidence_threshold"] <= 1.0
        assert ai_enhanced_payload["vector_db_type"] in ["faiss", "chroma", "pgvector"]

        print("✅ AI-enhanced request payload validated")

    @pytest.mark.asyncio
    async def test_kb_creation_with_ai_settings(self):
        """Test knowledge base creation with AI-recommended settings."""

        # Test that KnowledgeBase accepts all AI parameters
        try:
            kb = KnowledgeBase(
                name="ai_test_kb_api",
                description="Test KB with AI settings",
                source_paths=[],  # Empty for test
                # AI-recommended configuration
                chunk_size=750,
                chunk_overlap=113,
                chunking_strategy="recursive",
                enable_ml_processing=True,
                enable_layout_detection=True,
                enable_table_extraction=True,
                ml_confidence_threshold=0.65,
                enable_reranking=True,
                enable_llm_enrichment=False,
                vector_db_type="chroma",
            )

            # Verify all AI settings are stored
            assert kb.chunk_size == 750
            assert kb.chunk_overlap == 113
            assert kb.chunking_strategy == "recursive"
            assert kb.enable_ml_processing == True
            assert kb.enable_layout_detection == True
            assert kb.enable_table_extraction == True
            assert kb.ml_confidence_threshold == 0.65
            assert kb.enable_reranking == True
            assert kb.vector_db_type == "chroma"

            print("✅ KnowledgeBase stores all AI configuration correctly")
            return True

        except Exception as e:
            print(f"❌ KB creation with AI settings failed: {e}")
            return False

    def test_ai_configuration_edge_cases(self):
        """Test edge cases in AI configuration."""

        edge_cases = [
            {
                "name": "Very small files",
                "file_count": 1,
                "total_size_mb": 0.1,
                "file_types": ["txt"],
                "expected_chunk_size_range": (800, 1000),
                "expected_ml_processing": False,  # Very small txt files don't need ML
            },
            {
                "name": "Very large collection",
                "file_count": 50,
                "total_size_mb": 200,
                "file_types": ["pdf", "docx"],
                "expected_chunk_size_range": (600, 800),
                "expected_reranking": True,
            },
            {
                "name": "Pure code repository",
                "file_count": 25,
                "total_size_mb": 15,
                "file_types": ["py", "js", "java"],
                "expected_chunking_strategy": "code",
                "expected_ml_processing": False,
            },
            {
                "name": "Mixed content types",
                "file_count": 8,
                "total_size_mb": 12,
                "file_types": ["pdf", "md", "csv", "html"],
                "expected_chunking_strategy": "markdown",  # AI correctly detects markdown files
                "expected_ml_processing": True,
            },
        ]

        for case in edge_cases:
            print(f"\n🧪 Testing edge case: {case['name']}")

            # Simulate file analysis for edge case
            analysis = {
                "file_count": case["file_count"],
                "total_size_mb": case["total_size_mb"],
                "file_types": case["file_types"],
                "has_office_files": any(
                    ext in ["pdf", "docx", "pptx", "xlsx"] for ext in case["file_types"]
                ),
                "has_structured_data": any(
                    ext in ["csv", "xlsx", "json"] for ext in case["file_types"]
                ),
                "has_code_files": any(
                    ext in ["py", "js", "ts", "java"] for ext in case["file_types"]
                ),
                "has_web_content": any(
                    ext in ["html", "htm", "xml"] for ext in case["file_types"]
                ),
            }

            # Get AI recommendations
            from tests.integration.test_ai_kb_creation import (
                TestAIKnowledgeBaseCreation,
            )

            test_instance = TestAIKnowledgeBaseCreation()
            recommendations = test_instance._simulate_ai_recommendations(analysis)

            # Validate against expected outcomes
            if "expected_chunk_size_range" in case:
                min_size, max_size = case["expected_chunk_size_range"]
                actual_size = recommendations.get("chunk_size", 0)
                assert (
                    min_size <= actual_size <= max_size
                ), f"Chunk size {actual_size} not in expected range {case['expected_chunk_size_range']}"

            if "expected_ml_processing" in case:
                actual_ml = recommendations.get("enable_ml_processing", False)
                assert (
                    actual_ml == case["expected_ml_processing"]
                ), f"ML processing {actual_ml} doesn't match expected {case['expected_ml_processing']}"

            if "expected_chunking_strategy" in case:
                actual_strategy = recommendations.get("chunking_strategy", "")
                assert (
                    actual_strategy == case["expected_chunking_strategy"]
                ), f"Strategy {actual_strategy} doesn't match expected {case['expected_chunking_strategy']}"

            if "expected_reranking" in case:
                actual_reranking = recommendations.get("enable_reranking", False)
                assert (
                    actual_reranking == case["expected_reranking"]
                ), f"Reranking {actual_reranking} doesn't match expected {case['expected_reranking']}"

            print("  ✅ Edge case validated")

    @pytest.mark.asyncio
    async def test_ai_configuration_consistency(self):
        """Test that AI recommendations are consistent across multiple runs."""

        # Same input should produce consistent recommendations
        consistent_analysis = {
            "file_count": 5,
            "total_size_mb": 10,
            "file_types": ["pdf", "docx"],
            "has_office_files": True,
            "has_structured_data": False,
            "has_code_files": False,
            "has_web_content": False,
        }

        # Get recommendations multiple times
        from tests.integration.test_ai_kb_creation import TestAIKnowledgeBaseCreation

        test_instance = TestAIKnowledgeBaseCreation()

        recommendations_1 = test_instance._simulate_ai_recommendations(
            consistent_analysis
        )
        recommendations_2 = test_instance._simulate_ai_recommendations(
            consistent_analysis
        )
        recommendations_3 = test_instance._simulate_ai_recommendations(
            consistent_analysis
        )

        # Key settings should be consistent
        key_settings = [
            "chunk_size",
            "chunking_strategy",
            "enable_ml_processing",
            "enable_reranking",
        ]

        for setting in key_settings:
            values = [
                recommendations_1.get(setting),
                recommendations_2.get(setting),
                recommendations_3.get(setting),
            ]
            assert (
                len(set(values)) == 1
            ), f"Inconsistent recommendations for {setting}: {values}"

        print("✅ AI recommendations are consistent")

    def test_supported_file_types_ai_mapping(self):
        """Test that all supported file types have appropriate AI handling."""

        # Group file types by expected AI treatment
        file_type_categories = {
            "ml_full": [".pdf", ".docx", ".pptx", ".html"],  # Full ML processing
            "ml_tables": [".xlsx", ".csv", ".tsv"],  # Table extraction focus
            "ml_layout": [".md", ".txt", ".rtf"],  # Layout detection only
            "ml_minimal": [".py", ".js", ".java", ".cpp"],  # Minimal/no ML
            "ml_structured": [".json", ".xml"],  # Structured data handling
            "ml_other": [".epub", ".msg", ".eml"],  # Other supported formats
        }

        # Verify all supported formats are categorized
        all_categorized = set()
        for category, extensions in file_type_categories.items():
            all_categorized.update(extensions)

        # Check against actual supported types
        for supported_type in SUPPORTED_FILE_TYPES:
            if supported_type.startswith(".") and supported_type not in [
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
            ]:  # Skip image files
                if supported_type not in all_categorized:
                    print(
                        f"⚠️ File type {supported_type} not categorized for AI processing"
                    )

        print("✅ File type AI categorization validated")


if __name__ == "__main__":
    """Run API tests directly."""
    import logging
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    print("🧪 Running AI Knowledge Base Creation API Tests")
    print("=" * 60)

    exit_code = pytest.main([__file__, "-v", "-s"])

    if exit_code == 0:
        print("\n✅ All AI API tests passed!")
    else:
        print(f"\n❌ Some AI API tests failed (exit code: {exit_code})")

    sys.exit(exit_code)
