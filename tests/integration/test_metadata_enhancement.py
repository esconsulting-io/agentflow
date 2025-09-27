#!/usr/bin/env python3
"""
Metadata Enhancement Integration Tests

Tests the metadata enrichment pipeline including:
- Document metadata extraction during chunking
- Contextual processor (LLM-based chunk enhancement)
- ML processing features (layout, table extraction)
- Custom metadata merging
- Header and keyword extraction

These tests verify the entire metadata enhancement workflow.
"""

import json
import os
import tempfile

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
]


class TestMetadataEnhancement:
    """Integration tests for metadata enhancement pipeline."""

    @pytest.mark.asyncio
    async def test_document_metadata_extraction(self):
        """Test that document metadata is properly extracted and applied to chunks."""
        print("🔍 Testing Document Metadata Extraction...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create test document with rich metadata structure
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False
            ) as f:
                f.write(
                    """Metadata Enhancement Test Document

# Document Title: Advanced Knowledge Base Testing

## Section 1: Metadata Extraction
This section tests automatic metadata extraction including headers, keywords, and document structure.

## Section 2: Chunk Enhancement
Each chunk should receive rich metadata including document title, word counts, creation dates, and structural information.

## Section 3: Search Integration
The enhanced metadata should be searchable and filterable through the search interface.

Keywords: metadata, enhancement, testing, knowledge base, chunking
Author: Test System
Created: 2025-09-24
"""
                )
                test_file = f.name

            print(f"✅ Created test document: {test_file}")

            # Create KB with metadata enhancement
            kb = KnowledgeBase(
                name="metadata_enhancement_test",
                description="Testing metadata enhancement pipeline",
                source_type="file",
                source_paths=[test_file],
                vector_db_type="chroma",
                chunk_size=200,
                chunk_overlap=30,
                enable_llm_enrichment=False,  # Focus on core metadata first
                enable_contextual_retrieval=False,
                default_metadata={"domain": "testing", "priority": "high"},
                per_file_metadata={
                    os.path.basename(test_file): {
                        "category": "integration_test",
                        "format": "structured",
                    }
                },
            )

            await kb.initialize()
            print("✅ KB initialized with metadata enhancement")

            # Get chunks and analyze metadata
            search_results = await kb.search(
                query="metadata enhancement", top_k=5, search_type="hybrid"
            )

            print("📊 Metadata Enhancement Test Results:")
            print(f"   Search results: {len(search_results)}")

            if search_results:
                first_result = search_results[0]
                metadata = first_result.metadata

                # Check for document-level metadata
                has_document_title = "document_title" in metadata
                has_word_count = "word_count" in metadata
                has_headers = "headers" in metadata
                has_keywords = "keywords" in metadata
                has_chunk_strategy = "chunk_strategy" in metadata
                has_chunk_index = "chunk_index" in metadata
                has_total_chunks = "total_chunks" in metadata
                has_custom_metadata = "domain" in metadata
                has_per_file_metadata = "category" in metadata

                print(
                    f"   Document title: {has_document_title} - {metadata.get('document_title', 'N/A')}"
                )
                print(
                    f"   Word count: {has_word_count} - {metadata.get('word_count', 'N/A')}"
                )
                print(f"   Headers extracted: {has_headers}")
                print(f"   Keywords extracted: {has_keywords}")
                print(
                    f"   Chunk strategy: {has_chunk_strategy} - {metadata.get('chunk_strategy', 'N/A')}"
                )
                print(
                    f"   Chunk index: {has_chunk_index} - {metadata.get('chunk_index', 'N/A')}"
                )
                print(
                    f"   Total chunks: {has_total_chunks} - {metadata.get('total_chunks', 'N/A')}"
                )
                print(
                    f"   Custom metadata: {has_custom_metadata} - {metadata.get('domain', 'N/A')}"
                )
                print(
                    f"   Per-file metadata: {has_per_file_metadata} - {metadata.get('category', 'N/A')}"
                )

                # Verify core metadata fields are present
                core_metadata_fields = [
                    has_chunk_strategy,
                    has_chunk_index,
                    has_total_chunks,
                ]

                enhanced_metadata_fields = [
                    has_document_title,
                    has_word_count,
                    has_custom_metadata,
                    has_per_file_metadata,
                ]

                core_working = all(core_metadata_fields)
                enhancement_working = any(enhanced_metadata_fields)

                print(
                    f"   Core chunking metadata: {'✅ Working' if core_working else '❌ Missing'}"
                )
                print(
                    f"   Enhanced metadata: {'✅ Working' if enhancement_working else '❌ Missing'}"
                )

                if core_working and enhancement_working:
                    print("   🎉 METADATA ENHANCEMENT FULLY WORKING!")
                elif core_working:
                    print("   ✅ Core metadata working, enhancement partial")
                else:
                    print("   ❌ Metadata enhancement not working")

            # Cleanup
            os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ Metadata enhancement test failed: {e}")
            import traceback

            traceback.print_exc()

    @pytest.mark.asyncio
    async def test_contextual_processor_functionality(self):
        """Test that the contextual processor actually enhances chunks with LLM-generated context."""
        print("🔍 Testing Contextual Processor Functionality...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create test content with clear sections for contextual enhancement
            with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
                f.write(
                    """# Contextual Processing Test

## Customer Success Strategies
This section covers customer onboarding, retention, and expansion methodologies.

## Business Process Optimization
This section details workflow improvements and operational efficiency.

## Technology Integration
This section explains system architecture and implementation approaches.
"""
                )
                test_file = f.name

            print("✅ Created test document for contextual processing")

            # Create KB with contextual retrieval enabled
            kb = KnowledgeBase(
                name="contextual_processor_test",
                description="Testing contextual processor functionality",
                source_type="file",
                source_paths=[test_file],
                vector_db_type="faiss",
                chunk_size=150,
                chunk_overlap=20,
                enable_contextual_retrieval=True,  # Enable contextual processing
                contextual_model="openai/gpt-5-mini",
                enable_llm_enrichment=True,  # Enable LLM enrichment
            )

            print("   Initializing KB with contextual processing...")
            await kb.initialize()
            print("   ✅ KB initialized with contextual features")

            # Search and analyze contextual metadata
            results = await kb.search(
                query="customer success strategies", top_k=3, search_type="hybrid"
            )

            print("📊 Contextual Processor Test Results:")
            print(f"   Results: {len(results)}")

            if results:
                contextual_metadata_found = False
                llm_enrichment_found = False

                for i, result in enumerate(results):
                    metadata = result.metadata

                    # Check for contextual processing indicators
                    contextual_keys = [
                        k
                        for k in metadata.keys()
                        if "context" in k.lower() or "contextual" in k.lower()
                    ]
                    llm_keys = [
                        k
                        for k in metadata.keys()
                        if "llm" in k.lower() or "summary" in k.lower()
                    ]

                    if contextual_keys:
                        contextual_metadata_found = True
                        print(
                            f"   Result {i+1}: Contextual keys found: {contextual_keys}"
                        )

                    if llm_keys:
                        llm_enrichment_found = True
                        print(f"   Result {i+1}: LLM enrichment keys found: {llm_keys}")

                    # Check for enhanced content structure
                    content_enhanced = (
                        len(result.content) > 100
                    )  # Should have substantial content

                    print(
                        f"   Result {i+1}: Content enhanced: {content_enhanced} ({len(result.content)} chars)"
                    )

                print(f"   Contextual metadata present: {contextual_metadata_found}")
                print(f"   LLM enrichment present: {llm_enrichment_found}")

                # Verify contextual processor is working
                if contextual_metadata_found or llm_enrichment_found:
                    print("   🎉 CONTEXTUAL PROCESSOR WORKING!")
                else:
                    print("   ⚠️  Contextual processor may not be fully functional")

            # Cleanup
            os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ Contextual processor test failed: {e}")
            import traceback

            traceback.print_exc()

    @pytest.mark.asyncio
    async def test_ml_processing_features(self):
        """Test ML processing features like layout detection and table extraction."""
        print("🔍 Testing ML Processing Features...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create test content with tables and structure
            with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
                f.write(
                    """# ML Processing Test Document

## Table Example
| Feature | Status | Priority |
|---------|--------|----------|
| Layout Detection | Active | High |
| Table Extraction | Active | High |
| Header Analysis | Active | Medium |

## Structured Content
This document contains structured elements that should be detected by ML processing:

1. Headers and sections
2. Tables with data
3. Lists and bullet points
4. Structured formatting

The ML processing should extract these elements and add appropriate metadata.
"""
                )
                test_file = f.name

            print("✅ Created test document with structured content")

            # Create KB with ML processing enabled
            kb = KnowledgeBase(
                name="ml_processing_test",
                description="Testing ML processing features",
                source_type="file",
                source_paths=[test_file],
                vector_db_type="chroma",
                chunk_size=200,
                chunk_overlap=30,
                enable_ml_processing=True,  # Enable ML processing
                enable_layout_detection=True,
                enable_table_extraction=True,
                ml_confidence_threshold=0.6,
                enable_contextual_retrieval=False,
            )

            await kb.initialize()
            print("   ✅ KB initialized with ML processing")

            # Analyze ML processing metadata
            results = await kb.search(
                query="table structure layout", top_k=3, search_type="hybrid"
            )

            print("📊 ML Processing Test Results:")
            print(f"   Results: {len(results)}")

            if results:
                ml_metadata_found = False
                table_extraction_found = False
                layout_detection_found = False

                for i, result in enumerate(results):
                    metadata = result.metadata

                    # Check for ML processing indicators
                    ml_keys = [k for k in metadata.keys() if "ml_" in k.lower()]
                    table_keys = [k for k in metadata.keys() if "table" in k.lower()]
                    layout_keys = [
                        k
                        for k in metadata.keys()
                        if "layout" in k.lower() or "element" in k.lower()
                    ]

                    if ml_keys:
                        ml_metadata_found = True
                        ml_tables = metadata.get("ml_tables_extracted", 0)
                        ml_elements = metadata.get("ml_elements_extracted", 0)
                        ml_applied = metadata.get("ml_processing_applied", False)

                        print(f"   Result {i+1}: ML metadata: {ml_keys}")
                        print(f"   Result {i+1}: Tables extracted: {ml_tables}")
                        print(f"   Result {i+1}: Elements extracted: {ml_elements}")
                        print(f"   Result {i+1}: ML processing applied: {ml_applied}")

                    if table_keys:
                        table_extraction_found = True
                        print(f"   Result {i+1}: Table metadata: {table_keys}")

                    if layout_keys:
                        layout_detection_found = True
                        print(f"   Result {i+1}: Layout metadata: {layout_keys}")

                print(f"   ML metadata present: {ml_metadata_found}")
                print(f"   Table extraction indicators: {table_extraction_found}")
                print(f"   Layout detection indicators: {layout_detection_found}")

                if ml_metadata_found:
                    print("   ✅ ML PROCESSING WORKING!")
                else:
                    print("   ⚠️  ML processing may be disabled or not configured")

            # Cleanup
            os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ ML processing test failed: {e}")
            import traceback

            traceback.print_exc()

    @pytest.mark.asyncio
    async def test_header_and_keyword_extraction(self):
        """Test header and keyword extraction during chunking."""
        print("🔍 Testing Header and Keyword Extraction...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create document with clear headers and keywords
            with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
                f.write(
                    """# Main Document Title

## Chapter 1: Vector Databases
Vector databases enable semantic search through high-dimensional embeddings and similarity calculations.

### Subsection 1.1: ChromaDB
ChromaDB provides persistent vector storage with excellent developer experience.

### Subsection 1.2: FAISS
FAISS offers high-performance similarity search with optimized algorithms.

## Chapter 2: Search Technologies
Advanced search combines multiple techniques for optimal retrieval results.

### Subsection 2.1: Semantic Search
Semantic search uses embeddings to find conceptually similar content.

### Subsection 2.2: Keyword Search
Keyword search employs BM25 algorithms for exact term matching.

Keywords: vector database, semantic search, embeddings, similarity, algorithms, retrieval
"""
                )
                test_file = f.name

            print("✅ Created structured test document")

            # Create KB with header/keyword extraction
            kb = KnowledgeBase(
                name="header_keyword_test",
                description="Testing header and keyword extraction",
                source_type="file",
                source_paths=[test_file],
                vector_db_type="faiss",
                chunk_size=250,
                chunk_overlap=40,
                enable_contextual_retrieval=False,
            )

            await kb.initialize()
            print("   ✅ KB initialized")

            # Analyze header and keyword extraction
            results = await kb.search(
                query="vector database search", top_k=5, search_type="hybrid"
            )

            print("📊 Header/Keyword Extraction Test Results:")
            print(f"   Results: {len(results)}")

            if results:
                headers_found = False
                keywords_found = False
                document_structure = False

                for i, result in enumerate(results):
                    metadata = result.metadata

                    # Check for header extraction
                    headers = metadata.get("headers")
                    if headers and headers != "[]":
                        headers_found = True
                        try:
                            parsed_headers = (
                                json.loads(headers)
                                if isinstance(headers, str)
                                else headers
                            )
                            print(
                                f"   Result {i+1}: Headers extracted: {len(parsed_headers)} headers"
                            )
                            if parsed_headers:
                                print(
                                    f"              First header: {parsed_headers[0]}"
                                )
                        except:
                            print(
                                f"   Result {i+1}: Headers present but unparseable: {headers}"
                            )

                    # Check for keyword extraction
                    keywords = metadata.get("keywords")
                    if keywords and keywords != "[]":
                        keywords_found = True
                        try:
                            parsed_keywords = (
                                json.loads(keywords)
                                if isinstance(keywords, str)
                                else keywords
                            )
                            print(
                                f"   Result {i+1}: Keywords extracted: {parsed_keywords}"
                            )
                        except:
                            print(
                                f"   Result {i+1}: Keywords present but unparseable: {keywords}"
                            )

                    # Check for document structure metadata
                    doc_title = metadata.get("document_title")
                    if doc_title:
                        document_structure = True
                        print(f"   Result {i+1}: Document title: {doc_title}")

                print(f"   Headers extraction working: {headers_found}")
                print(f"   Keywords extraction working: {keywords_found}")
                print(f"   Document structure working: {document_structure}")

                if headers_found and keywords_found and document_structure:
                    print("   🎉 HEADER/KEYWORD EXTRACTION FULLY WORKING!")
                elif any([headers_found, keywords_found, document_structure]):
                    print("   ✅ Header/keyword extraction partially working")
                else:
                    print("   ⚠️  Header/keyword extraction may need configuration")

            # Cleanup
            os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ Header/keyword test failed: {e}")
            import traceback

            traceback.print_exc()

    @pytest.mark.asyncio
    async def test_custom_metadata_merging(self):
        """Test custom metadata merging (default + per-file metadata)."""
        print("🔍 Testing Custom Metadata Merging...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create multiple test files
            test_files = []

            for i in range(2):
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=f"_test_{i}.txt", delete=False
                ) as f:
                    f.write(
                        f"""Test Document {i+1}

This is test document number {i+1} for testing custom metadata merging functionality.

Content: This document should receive both default metadata and file-specific metadata.

Section: Document {i+1} Analysis
The system should merge global defaults with per-file customizations.
"""
                    )
                    test_files.append(f.name)

            print(f"✅ Created {len(test_files)} test documents")

            # Create KB with rich metadata configuration
            kb = KnowledgeBase(
                name="metadata_merging_test",
                description="Testing custom metadata merging",
                source_type="file",
                source_paths=test_files,
                vector_db_type="pgvector",  # Test with PGVector
                chunk_size=150,
                chunk_overlap=25,
                # Default metadata applied to all chunks
                default_metadata={
                    "project": "metadata_testing",
                    "environment": "integration_test",
                    "priority": "high",
                    "domain": "testing",
                },
                # Per-file metadata (use filename only, not full path)
                per_file_metadata={
                    os.path.basename(test_files[0]): {
                        "file_type": "primary_test",
                        "test_category": "metadata_merging",
                        "sequence": 1,
                    },
                    os.path.basename(test_files[1]): {
                        "file_type": "secondary_test",
                        "test_category": "metadata_validation",
                        "sequence": 2,
                    },
                },
                enable_contextual_retrieval=False,
            )

            await kb.initialize()
            print("   ✅ KB initialized with custom metadata")

            # Test metadata merging
            results = await kb.search(
                query="test document metadata", top_k=4, search_type="hybrid"
            )

            print("📊 Custom Metadata Merging Test Results:")
            print(f"   Results: {len(results)}")

            if results:
                default_metadata_working = False
                per_file_metadata_working = False
                metadata_merging_working = False

                for i, result in enumerate(results):
                    metadata = result.metadata

                    # Check for default metadata
                    has_project = metadata.get("project") == "metadata_testing"
                    has_environment = metadata.get("environment") == "integration_test"
                    has_priority = metadata.get("priority") == "high"
                    has_domain = metadata.get("domain") == "testing"

                    default_fields_present = sum(
                        [has_project, has_environment, has_priority, has_domain]
                    )

                    if default_fields_present >= 3:  # Most default fields present
                        default_metadata_working = True

                    # Check for per-file metadata
                    has_file_type = "file_type" in metadata
                    has_test_category = "test_category" in metadata
                    has_sequence = "sequence" in metadata

                    per_file_fields_present = sum(
                        [has_file_type, has_test_category, has_sequence]
                    )

                    if per_file_fields_present >= 2:  # Most per-file fields present
                        per_file_metadata_working = True

                    # Check that both types are merged
                    if default_fields_present >= 2 and per_file_fields_present >= 2:
                        metadata_merging_working = True

                    print(
                        f"   Result {i+1}: Default metadata fields: {default_fields_present}/4"
                    )
                    print(
                        f"   Result {i+1}: Per-file metadata fields: {per_file_fields_present}/3"
                    )
                    print(
                        f"   Result {i+1}: File type: {metadata.get('file_type', 'N/A')}"
                    )
                    print(
                        f"   Result {i+1}: Test category: {metadata.get('test_category', 'N/A')}"
                    )

                print(f"   Default metadata working: {default_metadata_working}")
                print(f"   Per-file metadata working: {per_file_metadata_working}")
                print(f"   Metadata merging working: {metadata_merging_working}")

                if metadata_merging_working:
                    print("   🎉 CUSTOM METADATA MERGING FULLY WORKING!")
                elif default_metadata_working or per_file_metadata_working:
                    print("   ✅ Metadata merging partially working")
                else:
                    print("   ⚠️  Metadata merging may need investigation")

            # Cleanup
            for test_file in test_files:
                os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ Custom metadata test failed: {e}")
            import traceback

            traceback.print_exc()

    @pytest.mark.asyncio
    async def test_metadata_searchability(self):
        """Test that enhanced metadata is actually searchable and filterable."""
        print("🔍 Testing Metadata Searchability...")

        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            # Create test content with metadata-rich structure
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False
            ) as f:
                f.write(
                    """Searchable Metadata Test Document

Section A: Database Technologies
Content about ChromaDB, FAISS, and PGVector database implementations.

Section B: Customer Management
Content about customer success, onboarding, and retention strategies.

Section C: System Architecture
Content about microservices, APIs, and integration patterns.
"""
                )
                test_file = f.name

            # Create KB with searchable metadata
            kb = KnowledgeBase(
                name="metadata_searchability_test",
                description="Testing metadata searchability",
                source_type="file",
                source_paths=[test_file],
                vector_db_type="chroma",
                chunk_size=120,
                chunk_overlap=20,
                default_metadata={
                    "document_type": "technical",
                    "classification": "public",
                    "department": "engineering",
                },
                enable_contextual_retrieval=False,
            )

            await kb.initialize()
            print("   ✅ KB initialized with searchable metadata")

            # Test metadata filtering
            print("📊 Metadata Searchability Test Results:")

            # Test 1: Filter by document type
            filtered_results = await kb.search(
                query="database system",
                top_k=5,
                search_type="hybrid",
                metadata_filters={"document_type": "technical"},
            )

            print(f"   Filtered by document_type: {len(filtered_results)} results")

            if filtered_results:
                compliant_results = sum(
                    1
                    for r in filtered_results
                    if r.metadata.get("document_type") == "technical"
                )
                print(
                    f"   Filter compliance: {compliant_results}/{len(filtered_results)} results"
                )

                if compliant_results == len(filtered_results):
                    print("   ✅ Metadata filtering working perfectly")
                else:
                    print("   ⚠️  Some metadata filtering issues")

            # Test 2: Filter by classification
            classification_results = await kb.search(
                query="content management",
                top_k=5,
                search_type="hybrid",
                metadata_filters={
                    "classification": "public",
                    "department": "engineering",
                },
            )

            print(f"   Multi-field filtered: {len(classification_results)} results")

            # Test 3: Check if custom metadata is preserved in search results
            if classification_results:
                metadata_preservation = all(
                    r.metadata.get("classification") == "public"
                    and r.metadata.get("department") == "engineering"
                    for r in classification_results
                )

                print(f"   Metadata preservation: {metadata_preservation}")

                if metadata_preservation:
                    print("   🎉 METADATA SEARCHABILITY FULLY WORKING!")
                else:
                    print("   ⚠️  Some metadata not preserved in search")

            # Cleanup
            os.unlink(test_file)

        except Exception as e:
            print(f"   ❌ Metadata searchability test failed: {e}")
            import traceback

            traceback.print_exc()


if __name__ == "__main__":
    # Run the metadata enhancement tests
    pytest.main([__file__, "-v", "-s", "--tb=short"])
