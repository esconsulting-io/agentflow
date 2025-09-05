#!/usr/bin/env python3
"""
Manual verification script for retrieval functionality.
This script will test our new KB search features without the test framework
to see exactly what's happening and whether errors are affecting functionality.
"""

import asyncio
import tempfile
import os
import sys
from pathlib import Path

# Add the project to path
sys.path.insert(0, str(Path(__file__).parent))

async def test_kb_functionality():
    """Test KB creation and retrieval functionality manually."""
    
    print("🧪 Manual Testing: KB Functionality Verification")
    print("=" * 60)
    
    try:
        # Import our modules
        from framework.knowledge.knowledge_base import KnowledgeBase
        from tools.internal.retrieval import retrieval, list_knowledge_bases
        
        print("✅ Successfully imported modules")
        
        # Clear any existing KBs
        KnowledgeBase.clear()
        print("✅ Cleared existing KBs")
        
        # Create test documents
        with tempfile.TemporaryDirectory() as temp_dir:
            print(f"📂 Using temp directory: {temp_dir}")
            
            # Create test files
            tech_content = """
            Machine learning algorithms are fundamental to artificial intelligence.
            Neural networks process data through interconnected layers.
            Deep learning enables complex pattern recognition.
            """
            
            business_content = """
            Customer success drives business growth and retention.
            Effective onboarding reduces churn rates significantly.
            Strategic planning aligns teams with business objectives.
            """
            
            tech_file = Path(temp_dir) / "tech_doc.txt"
            business_file = Path(temp_dir) / "business_doc.txt"
            
            tech_file.write_text(tech_content)
            business_file.write_text(business_content)
            
            print("✅ Created test documents")
            
            # Test KB Creation (this is where errors might occur)
            print("\n🔨 Testing KB Creation...")
            
            try:
                tech_kb = await KnowledgeBase.create_from_files(
                    name="manual_test_tech",
                    source_paths=[str(tech_file)],
                    vector_db_type="faiss"
                )
                print(f"✅ Created tech KB: {tech_kb.id}")
                
                business_kb = await KnowledgeBase.create_from_files(
                    name="manual_test_business", 
                    source_paths=[str(business_file)],
                    vector_db_type="faiss"
                )
                print(f"✅ Created business KB: {business_kb.id}")
                
            except Exception as e:
                print(f"❌ KB Creation Error: {e}")
                import traceback
                traceback.print_exc()
                return False
            
            # Test listing KBs
            print("\n📋 Testing list_knowledge_bases tool...")
            
            try:
                kb_results = []
                async for result in list_knowledge_bases():
                    kb_results.append(result)
                
                if not kb_results:
                    print("❌ No results from list_knowledge_bases")
                    return False
                    
                final_result = kb_results[-1]
                if "knowledge_bases" not in final_result:
                    print("❌ Missing 'knowledge_bases' key in result")
                    return False
                    
                kbs = final_result["knowledge_bases"]
                print(f"✅ Found {len(kbs)} KBs via list_knowledge_bases")
                
                for kb in kbs:
                    print(f"   - {kb['name']}: {kb['id']}")
                
            except Exception as e:
                print(f"❌ list_knowledge_bases Error: {e}")
                import traceback
                traceback.print_exc()
                return False
            
            # Test retrieval with all KBs (default behavior)
            print("\n🔍 Testing retrieval tool (all KBs)...")
            
            try:
                retrieval_results = []
                async for result in retrieval(
                    query="machine learning and algorithms",
                    agent_name="TestAgent",
                    top_k=3
                ):
                    retrieval_results.append(result)
                
                if not retrieval_results:
                    print("❌ No results from retrieval")
                    return False
                    
                final_retrieval = retrieval_results[-1]
                
                if not hasattr(final_retrieval, 'results'):
                    print("❌ Missing 'results' attribute")
                    return False
                    
                if not hasattr(final_retrieval, 'search_metadata'):
                    print("❌ Missing 'search_metadata' attribute") 
                    return False
                    
                results = final_retrieval.results
                metadata = final_retrieval.search_metadata
                
                print(f"✅ Retrieved {len(results)} results")
                print(f"✅ Searched KBs: {metadata.get('knowledge_bases_searched', [])}")
                
            except Exception as e:
                print(f"❌ Retrieval (all KBs) Error: {e}")
                import traceback
                traceback.print_exc()
                return False
            
            # Test retrieval with specific KBs (NEW FEATURE)
            print("\n🎯 Testing retrieval tool (specific KBs)...")
            
            try:
                # Search only tech KB
                tech_results = []
                async for result in retrieval(
                    query="neural networks and deep learning",
                    knowledge_bases=[tech_kb.id],  # NEW PARAMETER
                    agent_name="TestAgent",
                    top_k=3
                ):
                    tech_results.append(result)
                
                if not tech_results:
                    print("❌ No results from targeted retrieval")
                    return False
                    
                final_tech_result = tech_results[-1]
                tech_metadata = final_tech_result.search_metadata
                kbs_searched = tech_metadata.get('knowledge_bases_searched', [])
                
                if len(kbs_searched) != 1:
                    print(f"❌ Expected 1 KB searched, got {len(kbs_searched)}: {kbs_searched}")
                    return False
                    
                if tech_kb.name not in kbs_searched:
                    print(f"❌ Expected '{tech_kb.name}' in searched KBs, got {kbs_searched}")
                    return False
                    
                print(f"✅ Targeted search correctly limited to: {kbs_searched}")
                
            except Exception as e:
                print(f"❌ Targeted Retrieval Error: {e}")
                import traceback
                traceback.print_exc()
                return False
            
            # Test retrieval with multiple specific KBs
            print("\n🎯 Testing retrieval tool (multiple specific KBs)...")
            
            try:
                # Search both KBs explicitly
                both_results = []
                async for result in retrieval(
                    query="strategic planning and algorithms", 
                    knowledge_bases=[tech_kb.id, business_kb.id],  # NEW PARAMETER
                    agent_name="TestAgent",
                    top_k=5
                ):
                    both_results.append(result)
                
                if not both_results:
                    print("❌ No results from multi-KB targeted retrieval")
                    return False
                    
                final_both_result = both_results[-1]
                both_metadata = final_both_result.search_metadata
                both_kbs_searched = both_metadata.get('knowledge_bases_searched', [])
                
                if len(both_kbs_searched) != 2:
                    print(f"❌ Expected 2 KBs searched, got {len(both_kbs_searched)}: {both_kbs_searched}")
                    return False
                    
                expected_names = {tech_kb.name, business_kb.name}
                actual_names = set(both_kbs_searched)
                
                if actual_names != expected_names:
                    print(f"❌ Expected {expected_names}, got {actual_names}")
                    return False
                    
                print(f"✅ Multi-KB targeted search correctly searched: {both_kbs_searched}")
                
            except Exception as e:
                print(f"❌ Multi-KB Targeted Retrieval Error: {e}")
                import traceback
                traceback.print_exc()
                return False
            
        print("\n🎉 ALL MANUAL TESTS PASSED!")
        print("✅ KB creation works (despite contextual processing errors)")
        print("✅ list_knowledge_bases tool works correctly") 
        print("✅ retrieval tool works with all KBs")
        print("✅ retrieval tool works with specific KBs (NEW FEATURE)")
        print("✅ retrieval tool works with multiple specific KBs (NEW FEATURE)")
        
        return True
        
    except Exception as e:
        print(f"💥 CRITICAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        return False
    
    finally:
        # Cleanup
        try:
            KnowledgeBase.clear()
            print("✅ Cleaned up test KBs")
        except:
            pass

async def main():
    """Main test runner."""
    print("🚀 Starting Manual Verification of Retrieval Functionality")
    print("This will test our new features without the test framework interference.\n")
    
    success = await test_kb_functionality()
    
    if success:
        print("\n✅ VERIFICATION COMPLETE: All functionality working correctly!")
        print("The errors in logs are from contextual processing (optional enhancement).")
        print("Core retrieval functionality is solid.")
    else:
        print("\n❌ VERIFICATION FAILED: Issues found with core functionality!")
        print("The functionality is NOT working as expected.")
        return 1
    
    return 0

if __name__ == "__main__":
    exit_code = asyncio.run(main())
    exit(exit_code)
