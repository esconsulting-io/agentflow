#!/usr/bin/env python3
"""
Knowledge Base Fundamentals Test Script

Tests the core functionality of the KnowledgeBase class including:
- KnowledgeBase Creation & Initialization
- Registry Operations
- Search Functionality 
- Stats and Metadata
- Error Handling

Usage:
    python test_knowledge_base_fundamentals.py [--verbose] [--log-file PATH]
"""

import sys
import os
import asyncio
import time
import argparse
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir
while agentflow_root.name != 'agentflow' and agentflow_root.parent != agentflow_root:
    agentflow_root = agentflow_root.parent
sys.path.append(str(agentflow_root))

# Import knowledge base components  
from framework.knowledge.knowledge_base import KnowledgeBase, Document
from framework.knowledge.search_models import SearchType

# Test data paths
TEST_FILES_DIR = Path(__file__).parent.parent / "fixtures" / "sample_documents"
SAMPLE_FILES = ["sample1.txt", "sample2.md", "sample3.txt"]

class ResultsTracker:
    """Track test results with logging support"""
    
    def __init__(self, logger: logging.Logger):
        self.passed = 0
        self.failed = 0
        self.errors = []
        self.start_time = time.time()
        self.current_section = ""
        self.logger = logger
    
    def start_section(self, section_name: str):
        self.current_section = section_name
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"🔍 {section_name}")
        self.logger.info(f"{'='*60}")
    
    def test_passed(self, test_name: str):
        self.passed += 1
        self.logger.info(f"✅ {test_name}")
    
    def test_failed(self, test_name: str, error: str):
        self.failed += 1
        error_msg = f"{self.current_section} - {test_name}: {error}"
        self.errors.append(error_msg)
        self.logger.error(f"❌ {test_name}: {error}")
    
    def summary(self) -> bool:
        duration = time.time() - self.start_time
        self.logger.info(f"\n{'='*70}")
        self.logger.info(f"📊 Knowledge Base Fundamentals Test Summary")
        self.logger.info(f"{'='*70}")
        self.logger.info(f"✅ Passed: {self.passed}")
        self.logger.info(f"❌ Failed: {self.failed}")
        self.logger.info(f"⏱️  Duration: {duration:.2f}s")
        self.logger.info(f"📈 Success Rate: {(self.passed/(self.passed+self.failed)*100):.1f}%")
        
        if self.errors:
            self.logger.error(f"\n🔍 Errors:")
            for error in self.errors:
                self.logger.error(f"  - {error}")
        
        return self.failed == 0

def get_sample_file_paths() -> List[str]:
    """Get absolute paths to sample files"""
    file_paths = []
    for filename in SAMPLE_FILES:
        file_path = TEST_FILES_DIR / filename
        if file_path.exists():
            file_paths.append(str(file_path.absolute()))
        else:
            print(f"⚠️  Sample file not found: {file_path}")
    return file_paths

def cleanup_test_kbs(logger: logging.Logger):
    """Clean up any test knowledge bases"""
    try:
        KnowledgeBase.clear()
        logger.info("🧹 Cleaned up test knowledge bases")
    except Exception as e:
        logger.warning(f"⚠️  Cleanup warning: {e}")

async def test_kb_creation_initialization(results: ResultsTracker, sample_files: List[str]):
    """Test KnowledgeBase Creation & Initialization"""
    results.start_section("1. KnowledgeBase Creation & Initialization")

    # Test 1.1: Basic constructor with minimal parameters
    try:
        kb_basic = KnowledgeBase(
            name="test_basic",
            description="Basic test knowledge base",
            source_paths=sample_files[:1]
        )
        
        assert kb_basic.name == "test_basic"
        assert kb_basic.description == "Basic test knowledge base"
        assert kb_basic.source_paths == sample_files[:1]
        assert kb_basic.search_type == SearchType.SEMANTIC
        assert kb_basic.top_k == 5
        assert kb_basic.id is not None and len(kb_basic.id) > 0
        
        results.test_passed("Basic constructor with minimal parameters")
        
    except Exception as e:
        results.test_failed("Basic constructor with minimal parameters", str(e))

    # Test 1.2: Constructor with all parameters
    try:
        kb_full = KnowledgeBase(
            name="test_full",
            description="Full test knowledge base",
            source_paths=sample_files,
            tags=["test", "full"],
            group="Test Group",
            icon="test-icon",
            source_type="file",
            chunk_size=300,
            chunk_overlap=25,
            search_type="hybrid",
            top_k=10,
            similarity_threshold=0.8,
            vector_db_type="faiss",
            enable_reranking=True,
            enable_query_rewriting=True,
            icon_variant="solid",
            icon_color="red"
        )
        
        assert kb_full.name == "test_full"
        assert kb_full.tags == ["test", "full"]
        assert kb_full.group == "Test Group"
        assert kb_full.chunk_size == 300
        assert kb_full.chunk_overlap == 25
        assert kb_full.search_type == SearchType.HYBRID
        assert kb_full.top_k == 10
        assert kb_full.similarity_threshold == 0.8
        assert kb_full.enable_reranking == True
        assert kb_full.enable_query_rewriting == True
        
        results.test_passed("Constructor with all parameters")
        
    except Exception as e:
        results.test_failed("Constructor with all parameters", str(e))

    # Test 1.3: Search type validation
    try:
        for search_type in ["semantic", "keyword", "hybrid"]:
            kb_search = KnowledgeBase(
                name=f"test_search_{search_type}",
                description=f"Test {search_type} search",
                source_paths=sample_files[:1],
                search_type=search_type
            )
            assert kb_search.search_type.value == search_type
        
        results.test_passed("Valid search type validation")
        
    except Exception as e:
        results.test_failed("Valid search type validation", str(e))

    # Test 1.4: Invalid search type handling
    try:
        try:
            kb_invalid = KnowledgeBase(
                name="test_invalid",
                description="Invalid search type test",
                source_paths=sample_files[:1],
                search_type="invalid_type"
            )
            results.test_failed("Invalid search type handling", "Expected ValueError but none was raised")
        except ValueError:
            results.test_passed("Invalid search type handling")
        
    except Exception as e:
        results.test_failed("Invalid search type handling", str(e))

    # Test 1.5: Empty source paths handling
    try:
        kb_empty = KnowledgeBase(
            name="test_empty",
            description="Empty source paths test",
            source_paths=[]
        )
        
        assert kb_empty.source_paths == []
        results.test_passed("Empty source paths handling")
        
    except Exception as e:
        results.test_failed("Empty source paths handling", str(e))

async def test_registry_operations(results: ResultsTracker, sample_files: List[str]):
    """Test Registry Operations"""
    results.start_section("2. Registry Operations")
    
    cleanup_test_kbs(results.logger)

    # Test 2.1: Knowledge base registration
    try:
        kb_reg = KnowledgeBase(
            name="test_registry",
            description="Test registry operations",
            source_paths=sample_files[:1]
        )
        
        await KnowledgeBase.register(kb_reg, auto_initialize=False)
        
        assert KnowledgeBase.count() == 1
        assert KnowledgeBase.is_registered("test_registry")
        
        results.test_passed("Knowledge base registration")
        
    except Exception as e:
        results.test_failed("Knowledge base registration", str(e))

    # Test 2.2: Registry lookup by name
    try:
        kb_found = KnowledgeBase.get_by_name("test_registry")
        assert kb_found is not None
        assert kb_found.name == "test_registry"
        
        results.test_passed("Registry lookup by name")
        
    except Exception as e:
        results.test_failed("Registry lookup by name", str(e))

    # Test 2.3: Multiple knowledge base registration
    try:
        kb2 = KnowledgeBase(
            name="test_registry_2",
            description="Second test KB",
            source_paths=sample_files[:1]
        )
        await KnowledgeBase.register(kb2, auto_initialize=False)
        
        kb3 = KnowledgeBase(
            name="test_registry_3",
            description="Third test KB",
            source_paths=sample_files[:1]
        )
        await KnowledgeBase.register(kb3, auto_initialize=False)
        
        assert KnowledgeBase.count() == 3
        all_kbs = KnowledgeBase.get_all()
        assert len(all_kbs) == 3
        
        names = [kb.name for kb in all_kbs]
        assert "test_registry" in names
        assert "test_registry_2" in names
        assert "test_registry_3" in names
        
        results.test_passed("Multiple knowledge base registration")
        
    except Exception as e:
        results.test_failed("Multiple knowledge base registration", str(e))

    # Test 2.4: Registry cleanup
    try:
        KnowledgeBase.clear()
        
        assert KnowledgeBase.count() == 0
        assert not KnowledgeBase.is_registered("test_registry")
        assert KnowledgeBase.get("test_registry") is None
        
        results.test_passed("Registry cleanup")
        
    except Exception as e:
        results.test_failed("Registry cleanup", str(e))

async def test_search_functionality(results: ResultsTracker, sample_files: List[str]):
    """Test Search Functionality"""
    results.start_section("3. Search Functionality")
    
    cleanup_test_kbs(results.logger)

    # Test 3.1: Knowledge base initialization
    try:
        kb_search = KnowledgeBase(
            name="test_search",
            description="Test search functionality",
            source_paths=sample_files,
            search_type="semantic",
            top_k=3,
            similarity_threshold=0.3
        )
        
        await kb_search.initialize()
        
        assert kb_search._initialized == True
        results.test_passed("Knowledge base initialization")
        
    except Exception as e:
        results.test_failed("Knowledge base initialization", str(e))
        return

    # Test 3.2: Basic semantic search
    try:
        search_results = await kb_search.search(
            query="machine learning algorithms",
            top_k=3
        )
        
        assert isinstance(search_results, list)
        assert len(search_results) > 0
        
        for doc in search_results:
            assert hasattr(doc, 'content')
            assert hasattr(doc, 'metadata')
            assert len(doc.content) > 0
        
        results.test_passed("Basic semantic search")
        
    except Exception as e:
        results.test_failed("Basic semantic search", str(e))

    # Test 3.3: Search with different search types
    try:
        queries = [
            ("machine learning", "semantic"),
            ("API authentication", "keyword"),
            ("customer support", "hybrid")
        ]
        
        for query, search_type in queries:
            try:
                search_results = await kb_search.search(
                    query=query,
                    search_type=search_type,
                    top_k=2
                )
                
                assert isinstance(search_results, list)
                assert len(search_results) > 0
                
            except Exception as e:
                results.test_failed(f"Search with {search_type} type", str(e))
                break
        else:
            results.test_passed("Search with different search types")
        
    except Exception as e:
        results.test_failed("Search with different search types", str(e))

async def test_stats_metadata(results: ResultsTracker, kb_search):
    """Test Stats and Metadata"""
    results.start_section("4. Stats and Metadata")

    if kb_search is None:
        results.test_failed("Stats and Metadata section", "KB search object is None")
        return

    try:
        # Test 4.1: Basic stats retrieval
        try:
            stats = kb_search.get_stats()
            
            assert isinstance(stats, dict)
            
            expected_keys = ['total_documents', 'total_chunks', 'status', 'initialized']
            for key in expected_keys:
                assert key in stats, f"Missing key: {key}"
            
            assert isinstance(stats['total_documents'], int)
            assert isinstance(stats['total_chunks'], int)
            assert isinstance(stats['initialized'], bool)
            assert stats['initialized'] == True
            
            results.test_passed("Basic stats retrieval")
            
        except Exception as e:
            results.test_failed("Basic stats retrieval", str(e))
        
        # Test 4.2: KB metadata via to_dict()
        try:
            kb_dict = kb_search.to_dict()
            
            assert isinstance(kb_dict, dict)
            
            expected_keys = ['name', 'description', 'tags', 'group', 'capabilities', 'search_type', 'top_k', 'similarity_threshold']
            for key in expected_keys:
                assert key in kb_dict, f"Missing key: {key}"
            
            assert kb_dict['name'] == "test_search_final"
            assert kb_dict['description'] == "Test search functionality"
            assert isinstance(kb_dict['capabilities'], dict)
            assert kb_dict['search_type'] == "semantic"
            assert kb_dict['top_k'] == 3
            assert kb_dict['similarity_threshold'] == 0.3
            
            results.test_passed("KB metadata via to_dict()")
            
        except Exception as e:
            results.test_failed("KB metadata via to_dict()", str(e))
            
    except Exception as e:
        results.test_failed("Stats and Metadata section", f"Setup error: {str(e)}")

async def test_error_handling(results: ResultsTracker, sample_files: List[str]):
    """Test Error Handling"""
    results.start_section("5. Error Handling")

    # Test 5.1: Invalid search type in constructor
    try:
        try:
            kb_invalid = KnowledgeBase(
                name="test_invalid_search",
                description="Test invalid search type",
                source_paths=sample_files[:1],
                search_type="invalid_search_type"
            )
            results.test_failed("Invalid search type in constructor", "Expected ValueError not raised")
        except ValueError:
            results.test_passed("Invalid search type in constructor")
        except Exception as e:
            results.test_failed("Invalid search type in constructor", f"Unexpected error: {str(e)}")
            
    except Exception as e:
        results.test_failed("Invalid search type in constructor", str(e))

    # Test 5.2: Missing source files
    try:
        kb_missing = KnowledgeBase(
            name="test_missing_files",
            description="Test missing source files",
            source_paths=["/nonexistent/file.txt"]
        )
        
        # Initialize and check that it handles missing files gracefully
        await kb_missing.initialize()
        
        # Check that the KB is initialized but has no documents
        stats = kb_missing.get_stats()
        assert stats['total_documents'] == 0
        assert stats['total_chunks'] == 0
        assert stats['initialized'] == True
        
        results.test_passed("Missing source files")
            
    except Exception as e:
        results.test_failed("Missing source files", str(e))

    # Test 5.3: Registry error handling
    try:
        non_existent = KnowledgeBase.get("non_existent_kb")
        assert non_existent is None
        
        non_existent_id = KnowledgeBase.get_by_id("non-existent-id")
        assert non_existent_id is None
        
        assert not KnowledgeBase.is_registered("non_existent_kb")
        
        results.test_passed("Registry error handling")
        
    except Exception as e:
        results.test_failed("Registry error handling", str(e))

async def run_all_tests(logger: logging.Logger) -> bool:
    """Run all knowledge base fundamental tests"""
    
    logger.info("🔧 Knowledge Base Fundamentals Test Environment Setup")
    logger.info("=" * 60)
    
    sample_files = get_sample_file_paths()
    logger.info(f"📁 Found {len(sample_files)} sample files")
    for file_path in sample_files:
        logger.info(f"  - {Path(file_path).name}")

    cleanup_test_kbs(logger)
    logger.info("🚀 Starting Knowledge Base Fundamentals Tests...")

    results = ResultsTracker(logger)
    
    # Initialize kb_search for later tests
    kb_search = None
    
    try:
        # Run all test sections
        await test_kb_creation_initialization(results, sample_files)
        await test_registry_operations(results, sample_files)
        await test_search_functionality(results, sample_files)
        
        # Create initialized KB for stats/metadata tests
        if sample_files:
            kb_search = KnowledgeBase(
                name="test_search_final",
                description="Test search functionality",
                source_paths=sample_files,
                search_type="semantic",
                top_k=3,
                similarity_threshold=0.3
            )
            await kb_search.initialize()
            
        await test_stats_metadata(results, kb_search)
        await test_error_handling(results, sample_files)
        
        # Final cleanup
        cleanup_test_kbs(logger)
        results.test_passed("Final registry cleanup")
        
    except Exception as e:
        results.test_failed("Test execution", str(e))
    
    finally:
        cleanup_test_kbs(logger)
    
    # Display summary
    success = results.summary()
    
    logger.info(f"\n🔍 Test Details:")
    logger.info(f"   - Test Environment: Direct KnowledgeBase class testing")
    logger.info(f"   - Sample Files Used: {len(sample_files)}")
    logger.info(f"   - Registry Operations: Tested")
    logger.info(f"   - Search Functionality: Tested")
    logger.info(f"   - Error Handling: Tested")
    logger.info(f"   - Stats and Metadata: Tested")

    if success:
        logger.info(f"\n🎉 All Knowledge Base Fundamentals Tests PASSED!")
        logger.info(f"   The KnowledgeBase class is working correctly.")
        logger.info(f"   Ready for integration with agents and API testing.")
    else:
        logger.error(f"\n⚠️  Some tests FAILED. Review the errors above.")
        logger.error(f"   Fix any issues before proceeding to integration tests.")

    return success

def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration"""
    logger = logging.getLogger('kb_fundamentals_test')
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    
    # Clear any existing handlers
    logger.handlers.clear()
    
    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_formatter = logging.Formatter('%(message)s')
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)
    
    # File handler if specified
    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
    
    return logger

def main():
    """Main entry point for the test script"""
    parser = argparse.ArgumentParser(description='Run Knowledge Base Fundamentals Tests')
    parser.add_argument('--verbose', '-v', action='store_true', help='Enable verbose logging')
    parser.add_argument('--log-file', '-l', type=str, help='Log output to file')
    
    args = parser.parse_args()
    
    logger = setup_logging(args.verbose, args.log_file)
    
    try:
        success = asyncio.run(run_all_tests(logger))
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        logger.info("\n⚠️  Test interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"\n💥 Unexpected error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main() 