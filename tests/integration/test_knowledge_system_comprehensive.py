#!/usr/bin/env python3
"""
Test Suite: Knowledge Base System
============================================

Tests the knowledge base infrastructure including:
1. Knowledge base creation and configuration
2. Document ingestion and processing
3. Search functionality (semantic, keyword, hybrid)
4. Vector database integration
5. Query rewriting and reranking
"""

import asyncio
import os
import tempfile
from pathlib import Path
from typing import List, Dict, Any

from framework.knowledge.knowledge_base import KnowledgeBase, SearchType
from framework.agents.capabilities.knowledge.sources.file import FileKnowledgeSource
from framework.agents.capabilities.knowledge.vectordb.faiss_db import FaissVectorDB
from framework.agents.capabilities.knowledge.embedders.sentence_transformer import SentenceTransformerEmbedder

# Test results tracking
test_results = []


def test_passed(test_name: str, message: str = ""):
    """Record a test pass."""
    test_results.append({
        'test': test_name,
        'status': 'PASS',
        'message': message
    })
    print(f"✅ {test_name}: {message}")


def test_failed(test_name: str, error: str):
    """Record a test failure."""
    test_results.append({
        'test': test_name,
        'status': 'FAIL',
        'message': error
    })
    print(f"❌ {test_name}: {error}")


def print_section(title: str):
    """Print a formatted section header."""
    print(f"\n{'='*50}")
    print(f"📚 {title}")
    print('='*50)


def print_results():
    """Print final test results."""
    print("\n" + "="*50)
    print("📊 KNOWLEDGE SYSTEM TEST RESULTS")
    print("="*50)
    
    passed = sum(1 for r in test_results if r['status'] == 'PASS')
    failed = sum(1 for r in test_results if r['status'] == 'FAIL')
    total = len(test_results)
    
    print(f"✅ Passed: {passed}/{total} ({passed/total*100:.1f}%)")
    print(f"❌ Failed: {failed}/{total} ({failed/total*100:.1f}%)")
    
    if failed > 0:
        print("\nFailed Tests:")
        for result in test_results:
            if result['status'] == 'FAIL':
                print(f"  ❌ {result['test']}: {result['message']}")


def create_test_documents(temp_dir: Path) -> List[Path]:
    """Create test documents for knowledge base testing."""
    documents = []
    
    # Document 1: Technical content
    doc1 = temp_dir / "technical_guide.txt"
    doc1.write_text("""
    Machine Learning Fundamentals
    
    Machine learning is a subset of artificial intelligence that enables computers to learn and improve from experience without being explicitly programmed. The core concepts include:
    
    1. Supervised Learning: Training models on labeled data
    2. Unsupervised Learning: Finding patterns in unlabeled data
    3. Reinforcement Learning: Learning through interaction with environment
    
    Key algorithms include decision trees, neural networks, and support vector machines.
    """)
    documents.append(doc1)
    
    # Document 2: Business content
    doc2 = temp_dir / "business_strategy.txt"
    doc2.write_text("""
    Digital Transformation Strategy
    
    Digital transformation involves integrating digital technology into all business areas, fundamentally changing how organizations operate and deliver value to customers.
    
    Key pillars:
    - Customer Experience Enhancement
    - Operational Process Optimization
    - Business Model Innovation
    - Data-Driven Decision Making
    
    Success requires leadership commitment, employee training, and technology investment.
    """)
    documents.append(doc2)
    
    # Document 3: Product content
    doc3 = temp_dir / "product_features.txt"
    doc3.write_text("""
    Product Feature Overview
    
    Our AI-powered platform provides comprehensive solutions for modern enterprises:
    
    Features:
    - Natural Language Processing capabilities
    - Real-time analytics and reporting
    - Automated workflow management
    - Integration with existing systems
    - Scalable cloud infrastructure
    
    Benefits include improved efficiency, reduced costs, and enhanced customer satisfaction.
    """)
    documents.append(doc3)
    
    return documents


async def test_knowledge_base_creation():
    """Test knowledge base creation and configuration."""
    print_section("Knowledge Base Creation Tests")
    
    # Test 1: Basic knowledge base creation
    try:
        kb = KnowledgeBase(
            name="test_kb",
            description="Test knowledge base",
            source_paths=[],
            vector_db_type="faiss"
        )
        
        assert kb.name == "test_kb"
        assert kb.description == "Test knowledge base"
        assert kb.vector_db_type == "faiss"
        assert kb.id is not None
        
        test_passed("Basic KB creation", f"Created KB with ID: {kb.id}")
    except Exception as e:
        test_failed("Basic KB creation", str(e))
    
    # Test 2: Knowledge base with advanced features
    try:
        kb = KnowledgeBase(
            name="advanced_kb",
            description="Advanced knowledge base",
            source_paths=[],
            enable_reranking=True,
            enable_query_rewriting=True,
            top_k=10,
            similarity_threshold=0.7
        )
        
        assert kb.enable_reranking == True
        assert kb.enable_query_rewriting == True
        assert kb.top_k == 10
        assert kb.similarity_threshold == 0.7
        
        test_passed("Advanced KB creation", "Advanced features configured correctly")
    except Exception as e:
        test_failed("Advanced KB creation", str(e))
    
    # Test 3: Knowledge base registration
    try:
        kb = KnowledgeBase(
            name="registration_test",
            description="Testing registration",
            source_paths=[]
        )
        
        # Register the KB
        await KnowledgeBase.register(kb, auto_initialize=False)
        
        # Verify registration
        registered_kb = KnowledgeBase.get_by_name("registration_test")
        assert registered_kb is not None
        assert registered_kb.id == kb.id
        
        test_passed("KB registration", "Knowledge base registered successfully")
    except Exception as e:
        test_failed("KB registration", str(e))
    finally:
        # Clean up
        KnowledgeBase.clear()


async def test_document_ingestion():
    """Test document ingestion and processing."""
    print_section("Document Ingestion Tests")
    
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        
        # Create test documents
        test_docs = create_test_documents(temp_path)
        
        # Test 1: File source creation
        try:
            source_paths = [str(doc) for doc in test_docs]
            
            kb = KnowledgeBase(
                name="ingestion_test",
                description="Testing document ingestion",
                source_paths=source_paths,
                source_type="file",
                chunk_size=200,
                chunk_overlap=20
            )
            
            # Initialize the knowledge base
            await kb.initialize()
            
            assert kb._initialized == True
            assert kb.source is not None
            
            test_passed("File source creation", f"Initialized with {len(source_paths)} documents")
        except Exception as e:
            test_failed("File source creation", str(e))
        
        # Test 2: Document processing and chunking
        try:
            # Build the knowledge base
            await kb.build_or_load()
            
            # Check if documents were processed
            stats = kb.get_stats()
            assert stats['document_count'] > 0, "Should have processed documents"
            
            test_passed("Document processing", f"Processed {stats['document_count']} documents")
        except Exception as e:
            test_failed("Document processing", str(e))


async def test_search_functionality():
    """Test search functionality across different types."""
    print_section("Search Functionality Tests")
    
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        
        # Create test documents
        test_docs = create_test_documents(temp_path)
        source_paths = [str(doc) for doc in test_docs]
        
        try:
            # Create and initialize knowledge base
            kb = KnowledgeBase(
                name="search_test",
                description="Testing search functionality",
                source_paths=source_paths,
                source_type="file",
                top_k=5
            )
            
            await kb.initialize()
            await kb.build_or_load()
            
            # Test 1: Semantic search
            try:
                results = await kb.search(
                    "What is machine learning?",
                    search_type="semantic",
                    top_k=3
                )
                
                assert len(results) > 0, "Should return search results"
                assert len(results) <= 3, "Should respect top_k limit"
                
                # Check result structure
                first_result = results[0]
                assert hasattr(first_result, 'content'), "Result should have content"
                assert hasattr(first_result, 'metadata'), "Result should have metadata"
                
                test_passed("Semantic search", f"Found {len(results)} relevant results")
            except Exception as e:
                test_failed("Semantic search", str(e))
            
            # Test 2: Search with different parameters
            try:
                results = await kb.search(
                    "digital transformation business",
                    search_type="semantic",
                    top_k=2,
                    similarity_threshold=0.1
                )
                
                assert len(results) > 0, "Should find business-related content"
                
                test_passed("Parameterized search", f"Found {len(results)} business results")
            except Exception as e:
                test_failed("Parameterized search", str(e))
            
            # Test 3: Multiple query search
            try:
                queries = [
                    "machine learning algorithms",
                    "business strategy",
                    "product features"
                ]
                
                results = await kb.search_multiple_queries(queries, top_k=2)
                
                assert len(results) > 0, "Should return results for multiple queries"
                
                test_passed("Multiple query search", f"Processed {len(queries)} queries")
            except Exception as e:
                test_failed("Multiple query search", str(e))
            
        except Exception as e:
            test_failed("Search functionality setup", str(e))


async def test_vector_database_integration():
    """Test vector database integration."""
    print_section("Vector Database Integration Tests")
    
    # Test 1: FAISS vector database creation
    try:
        embedder = SentenceTransformerEmbedder()
        
        vector_db = FaissVectorDB(
            collection_name="test_collection",
            embedder=embedder,
            dimension=384  # Default dimension for sentence-transformers
        )
        
        assert vector_db.collection_name == "test_collection"
        assert vector_db.embedder == embedder
        
        test_passed("FAISS VectorDB creation", "Vector database created successfully")
    except Exception as e:
        test_failed("FAISS VectorDB creation", str(e))
    
    # Test 2: Embedder functionality
    try:
        embedder = SentenceTransformerEmbedder()
        
        # Test embedding generation
        text = "This is a test sentence for embedding"
        embedding = await embedder.embed_text(text)
        
        assert embedding is not None, "Should generate embedding"
        assert len(embedding) > 0, "Embedding should have dimensions"
        
        test_passed("Embedder functionality", f"Generated embedding with {len(embedding)} dimensions")
    except Exception as e:
        test_failed("Embedder functionality", str(e))


async def test_knowledge_base_registry():
    """Test knowledge base registry functionality."""
    print_section("Knowledge Base Registry Tests")
    
    # Clean up any existing registrations
    KnowledgeBase.clear()
    
    # Test 1: Registration and retrieval
    try:
        kb1 = KnowledgeBase(name="kb1", description="First KB", source_paths=[])
        kb2 = KnowledgeBase(name="kb2", description="Second KB", source_paths=[])
        
        # Register both
        await KnowledgeBase.register(kb1, auto_initialize=False)
        await KnowledgeBase.register(kb2, auto_initialize=False)
        
        # Test retrieval
        retrieved_kb1 = KnowledgeBase.get_by_name("kb1")
        retrieved_kb2 = KnowledgeBase.get_by_id(kb2.id)
        
        assert retrieved_kb1 is not None
        assert retrieved_kb2 is not None
        assert retrieved_kb1.id == kb1.id
        assert retrieved_kb2.id == kb2.id
        
        test_passed("Registry operations", "Registration and retrieval work correctly")
    except Exception as e:
        test_failed("Registry operations", str(e))
    
    # Test 2: List all knowledge bases
    try:
        all_kbs = KnowledgeBase.get_all()
        assert len(all_kbs) == 2, f"Expected 2 KBs, got {len(all_kbs)}"
        
        # Test count
        count = KnowledgeBase.count()
        assert count == 2, f"Expected count 2, got {count}"
        
        test_passed("Registry listing", f"Found {len(all_kbs)} registered KBs")
    except Exception as e:
        test_failed("Registry listing", str(e))
    
    # Test 3: Search across all knowledge bases
    try:
        # This would require initialized KBs, so we'll test the interface
        results = await KnowledgeBase.search_all(
            "test query",
            exclude_kbs=["kb1"]
        )
        
        # Should return empty results since KBs aren't initialized
        assert isinstance(results, dict), "Should return dictionary of results"
        
        test_passed("Search all KBs", "Search interface works correctly")
    except Exception as e:
        test_failed("Search all KBs", str(e))
    
    # Clean up
    KnowledgeBase.clear()


async def test_configuration_and_metadata():
    """Test configuration handling and metadata."""
    print_section("Configuration and Metadata Tests")
    
    # Test 1: Configuration serialization
    try:
        kb = KnowledgeBase(
            name="config_test",
            description="Testing configuration",
            source_paths=["/test/path"],
            tags=["test", "config"],
            group="Test Group",
            icon="database",
            chunk_size=300,
            chunk_overlap=30,
            top_k=8,
            similarity_threshold=0.6
        )
        
        # Test to_dict method
        config_dict = kb.to_dict()
        
        assert config_dict['name'] == "config_test"
        assert config_dict['description'] == "Testing configuration"
        assert config_dict['tags'] == ["test", "config"]
        assert config_dict['chunk_size'] == 300
        assert config_dict['top_k'] == 8
        
        test_passed("Configuration serialization", "Config serialized correctly")
    except Exception as e:
        test_failed("Configuration serialization", str(e))
    
    # Test 2: Search type validation
    try:
        kb = KnowledgeBase(
            name="validation_test",
            description="Testing validation",
            source_paths=[]
        )
        
        # Test valid search type
        valid_type = kb._validate_search_type("semantic")
        assert valid_type == SearchType.SEMANTIC
        
        # Test SearchType enum
        enum_type = kb._validate_search_type(SearchType.HYBRID)
        assert enum_type == SearchType.HYBRID
        
        test_passed("Search type validation", "Validation works correctly")
    except Exception as e:
        test_failed("Search type validation", str(e))
    
    # Test 3: Stats and metadata
    try:
        kb = KnowledgeBase(
            name="stats_test",
            description="Testing stats",
            source_paths=[]
        )
        
        stats = kb.get_stats()
        
        assert 'id' in stats
        assert 'name' in stats
        assert 'description' in stats
        assert 'document_count' in stats
        assert 'search_type' in stats
        
        test_passed("Stats and metadata", "Stats generated correctly")
    except Exception as e:
        test_failed("Stats and metadata", str(e))


async def main():
    """Run all knowledge system tests."""
    print("🚀 Starting Knowledge System Tests")
    print("="*50)
    
    try:
        # Run all test categories
        await test_knowledge_base_creation()
        await test_document_ingestion()
        await test_search_functionality()
        await test_vector_database_integration()
        await test_knowledge_base_registry()
        await test_configuration_and_metadata()
        
    except Exception as e:
        print(f"❌ Test suite failed: {e}")
        test_failed("Test suite execution", str(e))
    
    # Print final results
    print_results()
    
    # Return success/failure
    failed_count = sum(1 for r in test_results if r['status'] == 'FAIL')
    return failed_count == 0


if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1) 