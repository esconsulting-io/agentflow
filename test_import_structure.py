#!/usr/bin/env python3
"""
Simple test to verify that the refactored code structure imports correctly.
This test doesn't require external dependencies like tiktoken or sentence_transformers.
"""

import sys
import os

# Add the current directory to the Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def test_mixins_import():
    """Test that the mixins can be imported successfully."""
    try:
        # Test individual mixin imports
        from framework.knowledge.mixins.tokenizer import BM25Tokenizer, TokenizerFactory
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
        from framework.knowledge.mixins.result_fusion import ResultFusionStrategy, ReciprocalRankFusion
        from framework.knowledge.mixins.hybrid_search import HybridSearchMixin
        
        print("✅ All mixins imported successfully!")
        
        # Test that classes can be instantiated
        tokenizer = BM25Tokenizer()
        filter_mixin = MetadataFilterMixin()
        rrf_fusion = ReciprocalRankFusion()
        
        print("✅ All mixin classes can be instantiated!")
        
        # Test basic functionality
        tokens = tokenizer.tokenize("Hello world! This is a test.")
        print(f"✅ Tokenizer works: {tokens}")
        
        metadata = {"category": "test", "author": "John"}
        filters = {"category": "test"}
        matches = filter_mixin.matches_metadata_filters(metadata, filters)
        print(f"✅ Metadata filtering works: {matches}")
        
        return True
        
    except ImportError as e:
        print(f"❌ Import failed: {e}")
        return False
    except Exception as e:
        print(f"❌ Functionality test failed: {e}")
        return False

def test_vectordb_structure():
    """Test that the refactored vector DB classes have the right structure."""
    try:
        # Test FAISS structure (without instantiation due to dependencies)
        from framework.knowledge.vectordb.faiss_db import FaissVectorDB
        
        # Check that it has the expected methods
        expected_methods = ['add_documents', 'search', '_semantic_search', '_create_document_from_id']
        for method in expected_methods:
            if not hasattr(FaissVectorDB, method):
                print(f"❌ FaissVectorDB missing method: {method}")
                return False
        
        # Check inheritance
        from framework.knowledge.mixins import HybridSearchMixin
        from framework.knowledge.base import BaseVectorDB
        
        if not issubclass(FaissVectorDB, HybridSearchMixin):
            print("❌ FaissVectorDB does not inherit from HybridSearchMixin")
            return False
            
        if not issubclass(FaissVectorDB, BaseVectorDB):
            print("❌ FaissVectorDB does not inherit from BaseVectorDB") 
            return False
            
        print("✅ FaissVectorDB structure is correct!")
        
        # Test ChromaDB structure (without instantiation due to dependencies)
        from framework.knowledge.vectordb.chroma_db import ChromaVectorDB
        
        # Check that it has the expected methods
        for method in expected_methods:
            if not hasattr(ChromaVectorDB, method):
                print(f"❌ ChromaVectorDB missing method: {method}")
                return False
        
        # Check inheritance
        if not issubclass(ChromaVectorDB, HybridSearchMixin):
            print("❌ ChromaVectorDB does not inherit from HybridSearchMixin")
            return False
            
        if not issubclass(ChromaVectorDB, BaseVectorDB):
            print("❌ ChromaVectorDB does not inherit from BaseVectorDB")
            return False
            
        print("✅ ChromaVectorDB structure is correct!")
        return True
        
    except ImportError as e:
        print(f"❌ VectorDB import failed: {e}")
        return False
    except Exception as e:
        print(f"❌ VectorDB structure test failed: {e}")
        return False

def test_knowledge_exports():
    """Test that the knowledge package exports work correctly."""
    try:
        # This should not fail because we're not importing the heavy dependencies
        from framework.knowledge.mixins import (
            BM25Tokenizer,
            MetadataFilterMixin, 
            ResultFusionStrategy,
            ReciprocalRankFusion,
            HybridSearchMixin
        )
        
        print("✅ Knowledge package mixins export correctly!")
        return True
        
    except ImportError as e:
        print(f"❌ Knowledge package export failed: {e}")
        return False

def main():
    """Run all structure tests."""
    print("🚀 Testing refactored code structure...")
    print("="*50)
    
    tests = [
        ("Mixins Import", test_mixins_import),
        ("VectorDB Structure", test_vectordb_structure), 
        ("Knowledge Exports", test_knowledge_exports),
    ]
    
    results = []
    for test_name, test_func in tests:
        print(f"\n{'='*30}")
        print(f"Running: {test_name}")
        print('='*30)
        
        result = test_func()
        results.append((test_name, result))
    
    # Summary
    print(f"\n{'='*50}")
    print("TEST SUMMARY")
    print('='*50)
    
    all_passed = True
    for test_name, passed in results:
        status = "✅ PASSED" if passed else "❌ FAILED"
        print(f"{test_name}: {status}")
        if not passed:
            all_passed = False
    
    if all_passed:
        print("\n🎉 ALL STRUCTURE TESTS PASSED!")
        print("✅ Refactored code eliminates duplication successfully!")
        print("✅ Both FAISS and ChromaDB now use shared components!")
        print("✅ Future vector DB implementations can use the same mixins!")
    else:
        print("\n💥 SOME TESTS FAILED! Review implementation.")
    
    return all_passed

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)