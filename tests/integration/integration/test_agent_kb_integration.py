#!/usr/bin/env python3
"""
Agent Knowledge Base Integration Test Script

Tests the integration between agents and knowledge bases including:
- Agent KB Registration
- Retrieval Tool Integration
- Discovery and Metadata Integration
- Cross-agent functionality

Usage:
    python test_agent_kb_integration.py [--verbose] [--log-file PATH]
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
from framework.knowledge.knowledge_base import KnowledgeBase, SearchType, Document

# Import agent components
from framework.agents.base_agent import BaseAgent
from framework.registry import agent_registry

# Import tools
from framework.tools.internal.retrieval import retrieval

# Test data paths
TEST_FILES_DIR = Path(__file__).parent.parent.parent / "fixtures" / "sample_documents"
SAMPLE_FILES = ["sample1.txt", "sample2.md", "sample3.txt"]

class IntegrationTestResults:
    """Track integration test results with logging support"""
    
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
        self.logger.info(f"📊 Agent Knowledge Base Integration Test Summary")
        self.logger.info(f"{'='*70}")
        self.logger.info(f"✅ Passed: {self.passed}")
        self.logger.info(f"❌ Failed: {self.failed}")
        self.logger.info(f"⏱️  Total Duration: {duration:.2f}s")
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

def cleanup_registries(logger: logging.Logger):
    """Clean up agent and KB registries"""
    try:
        # Clear knowledge base registry
        KnowledgeBase.clear()
        
        # Clear agent registry
        agent_registry.clear()
        
        logger.info("🧹 Cleaned up registries")
    except Exception as e:
        logger.warning(f"⚠️  Cleanup warning: {e}")

class TestAgent(BaseAgent):
    """Simple test agent for integration testing"""
    
    def __init__(self, name: str = "test_agent"):
        super().__init__(
            name=name,
            description="Test agent for KB integration",
            enable_retrieval=True
        )
    
    def get_knowledge_base_metadata(self) -> dict:
        """Get metadata for all registered knowledge bases"""
        metadata = {}
        for kb_name in self.list_knowledge_bases():
            kb = KnowledgeBase.get(kb_name)
            if kb:
                metadata[kb_name] = kb.to_dict()
        return metadata
    
    def get_capabilities(self) -> dict:
        """Get agent capabilities"""
        return {
            "retrieval": True,
            "knowledge_bases": len(self.list_knowledge_bases()),
            "search_types": ["semantic", "keyword", "hybrid"]
        }

async def setup_test_resources(results: IntegrationTestResults, sample_files: List[str]) -> tuple:
    """Create test knowledge bases and agents"""
    results.start_section("0. Test Setup")
    
    test_kbs = {}
    test_agents = {}
    
    try:
        # Create KB 1: Machine Learning focused
        kb_ml = KnowledgeBase(
            name="test_kb_ml",
            description="Machine learning knowledge base",
            source_paths=[sample_files[0]],
            search_type="semantic",
            tags=["machine-learning", "AI"],
            group="Technical Documentation"
        )
        await kb_ml.initialize()
        await KnowledgeBase.register(kb_ml)
        test_kbs["ml"] = kb_ml
        results.test_passed("ML knowledge base creation")
        
    except Exception as e:
        results.test_failed("ML knowledge base creation", str(e))

    try:
        # Create KB 2: API Documentation focused  
        kb_api = KnowledgeBase(
            name="test_kb_api",
            description="API documentation knowledge base",
            source_paths=[sample_files[1]],
            search_type="hybrid",
            tags=["api", "documentation"],
            group="Technical Documentation"
        )
        await kb_api.initialize()
        await KnowledgeBase.register(kb_api)
        test_kbs["api"] = kb_api
        results.test_passed("API knowledge base creation")
        
    except Exception as e:
        results.test_failed("API knowledge base creation", str(e))

    try:
        # Create KB 3: Support Documentation focused
        kb_support = KnowledgeBase(
            name="test_kb_support", 
            description="Customer support knowledge base",
            source_paths=[sample_files[2]],
            search_type="keyword",
            tags=["support", "customer-service"],
            group="Business Documentation"
        )
        await kb_support.initialize()
        await KnowledgeBase.register(kb_support)
        test_kbs["support"] = kb_support
        results.test_passed("Support knowledge base creation")
        
    except Exception as e:
        results.test_failed("Support knowledge base creation", str(e))

    try:
        # Create test agent 1: Technical agent
        agent_tech = TestAgent("technical_agent")
        agent_registry["technical_agent"] = agent_tech
        test_agents["tech"] = agent_tech
        results.test_passed("Technical agent creation")
        
    except Exception as e:
        results.test_failed("Technical agent creation", str(e))

    try:
        # Create test agent 2: Support agent  
        agent_support = TestAgent("support_agent")
        agent_registry["support_agent"] = agent_support
        test_agents["support"] = agent_support
        results.test_passed("Support agent creation")
        
    except Exception as e:
        results.test_failed("Support agent creation", str(e))

    # Verify setup
    created_kbs = len([kb for kb in test_kbs.values() if kb])
    created_agents = len([agent for agent in test_agents.values() if agent])

    results.logger.info(f"\n📊 Setup Results:")
    results.logger.info(f"   Knowledge Bases: {created_kbs}/3")
    results.logger.info(f"   Test Agents: {created_agents}/2")
    results.logger.info(f"   Global KB Registry: {KnowledgeBase.count()} KBs")
    results.logger.info(f"   Agent Registry: {len(agent_registry)} agents")

    if created_kbs < 3 or created_agents < 2:
        results.logger.warning("⚠️  Some setup failed. Some tests may be skipped.")
    else:
        results.logger.info("✅ All test resources ready for integration testing!")
    
    return test_kbs, test_agents

async def test_agent_kb_registration(results: IntegrationTestResults, test_kbs: dict, test_agents: dict):
    """Test Agent KB Registration"""
    results.start_section("1. Agent KB Registration")

    if test_agents.get("tech") and test_kbs.get("ml"):
        # Test manual KB registration with agent
        try:
            agent = test_agents["tech"]
            kb = test_kbs["ml"]
            
            await agent.register_knowledge_base(kb)
            
            agent_kbs = agent.list_knowledge_bases()
            assert isinstance(agent_kbs, list)
            assert kb.name in agent_kbs
            
            results.test_passed("Manual KB registration with agent")
            
        except Exception as e:
            results.test_failed("Manual KB registration with agent", str(e))
        
        # Test multiple KB registration
        try:
            agent = test_agents["tech"]
            
            if test_kbs.get("api"):
                await agent.register_knowledge_base(test_kbs["api"])
            
            agent_kbs = agent.list_knowledge_bases()
            assert len(agent_kbs) >= 2
            
            results.test_passed("Multiple KB registration")
            
        except Exception as e:
            results.test_failed("Multiple KB registration", str(e))

    else:
        results.test_failed("Agent KB Registration", "Required test resources not available")

    # Test agent without registered KBs (should access global KBs)
    if test_agents.get("support"):
        try:
            agent = test_agents["support"]
            
            kb_list = agent.list_knowledge_bases()
            assert isinstance(kb_list, list)
            assert len(kb_list) > 0
            
            results.test_passed("Agent global KB access")
            
        except Exception as e:
            results.test_failed("Agent global KB access", str(e))
    else:
        results.test_failed("Agent global KB access", "Support agent not available")

async def test_retrieval_tool_integration(results: IntegrationTestResults, test_agents: dict):
    """Test Retrieval Tool Integration"""
    results.start_section("2. Retrieval Tool Integration")

    if test_agents.get("tech"):
        # Test basic retrieval tool functionality
        try:
            agent = test_agents["tech"]
            
            retrieval_results = []
            async for chunk in retrieval(
                query="machine learning algorithms",
                agent_name=agent.name,
                top_k=3
            ):
                retrieval_results.append(chunk)
            
            assert len(retrieval_results) > 0
            
            # Check for documents in results
            has_documents = False
            for result in retrieval_results:
                if isinstance(result, dict) and 'documents' in result:
                    has_documents = True
                    assert isinstance(result['documents'], list)
                    break
            
            if not has_documents:
                for result in retrieval_results:
                    if hasattr(result, '__dict__') and hasattr(result, 'documents'):
                        has_documents = True
                        break
            
            results.test_passed("Basic retrieval tool functionality")
            
        except Exception as e:
            results.test_failed("Basic retrieval tool functionality", str(e))

        # Test retrieval with different queries
        try:
            agent = test_agents["tech"]
            
            test_queries = [
                "API authentication",
                "customer support",
                "error handling"
            ]
            
            for query in test_queries:
                retrieval_results = []
                async for chunk in retrieval(
                    query=query,
                    agent_name=agent.name,
                    top_k=2
                ):
                    retrieval_results.append(chunk)
                
                assert len(retrieval_results) > 0
            
            results.test_passed("Retrieval with different queries")
            
        except Exception as e:
            results.test_failed("Retrieval with different queries", str(e))

    else:
        results.test_failed("Retrieval Tool Integration", "Tech agent not available")

    # Test multi-agent retrieval
    if test_agents.get("tech") and test_agents.get("support"):
        try:
            for agent_name, agent in [("tech", test_agents["tech"]), ("support", test_agents["support"])]:
                retrieval_results = []
                async for chunk in retrieval(
                    query="documentation",
                    agent_name=agent.name,
                    top_k=2
                ):
                    retrieval_results.append(chunk)
                
                assert len(retrieval_results) > 0
            
            results.test_passed("Multi-agent retrieval")
            
        except Exception as e:
            results.test_failed("Multi-agent retrieval", str(e))
    else:
        results.test_failed("Multi-agent retrieval", "Not all agents available")

async def test_discovery_metadata(results: IntegrationTestResults, test_agents: dict, test_kbs: dict):
    """Test Discovery and Metadata Integration"""
    results.start_section("3. Discovery and Metadata Integration")

    if test_agents.get("tech"):
        # Test agent KB discovery
        try:
            agent = test_agents["tech"]
            
            available_kbs = agent.list_knowledge_bases()
            assert isinstance(available_kbs, list)
            assert len(available_kbs) > 0
            
            test_kb_names = [kb.name for kb in test_kbs.values() if kb]
            found_test_kbs = [name for name in available_kbs if name in test_kb_names]
            assert len(found_test_kbs) > 0
            
            results.test_passed("Agent KB discovery")
            
        except Exception as e:
            results.test_failed("Agent KB discovery", str(e))
        
        # Test KB metadata access
        try:
            agent = test_agents["tech"]
            
            kb_metadata = agent.get_knowledge_base_metadata()
            assert isinstance(kb_metadata, dict)
            assert len(kb_metadata) > 0
            
            for kb_name, metadata in kb_metadata.items():
                assert isinstance(kb_name, str)
                assert isinstance(metadata, dict)
                expected_fields = ['description', 'tags', 'group', 'capabilities']
                for field in expected_fields:
                    if field in metadata:
                        assert isinstance(metadata[field], (str, list, dict))
            
            results.test_passed("KB metadata access")
            
        except Exception as e:
            results.test_failed("KB metadata access", str(e))
        
        # Test agent capability discovery
        try:
            agent = test_agents["tech"]
            
            capabilities = agent.get_capabilities()
            assert isinstance(capabilities, dict)
            
            assert 'retrieval' in capabilities or 'knowledge_retrieval' in capabilities
            
            results.test_passed("Agent capability discovery")
            
        except Exception as e:
            results.test_failed("Agent capability discovery", str(e))

    else:
        results.test_failed("Discovery and Metadata Integration", "Tech agent not available")

    # Test cross-agent metadata consistency
    if test_agents.get("tech") and test_agents.get("support"):
        try:
            tech_agent = test_agents["tech"]
            support_agent = test_agents["support"]
            
            tech_kbs = tech_agent.list_knowledge_bases()
            support_kbs = support_agent.list_knowledge_bases()
            
            common_kbs = set(tech_kbs) & set(support_kbs)
            assert len(common_kbs) > 0
            
            results.test_passed("Cross-agent metadata consistency")
            
        except Exception as e:
            results.test_failed("Cross-agent metadata consistency", str(e))
    else:
        results.test_failed("Cross-agent metadata consistency", "Not all agents available")

async def run_all_tests(logger: logging.Logger) -> bool:
    """Run all agent-KB integration tests"""
    
    logger.info("🔧 Agent-KB Integration Test Environment Setup")
    logger.info("=" * 50)
    
    sample_files = get_sample_file_paths()
    logger.info(f"📁 Found {len(sample_files)} sample files")
    for file_path in sample_files:
        logger.info(f"  - {Path(file_path).name}")

    cleanup_registries(logger)
    logger.info("🚀 Starting Agent Knowledge Base Integration Tests...")

    results = IntegrationTestResults(logger)
    test_kbs = {}
    test_agents = {}
    
    try:
        # Setup test resources
        test_kbs, test_agents = await setup_test_resources(results, sample_files)
        
        # Run all test sections
        await test_agent_kb_registration(results, test_kbs, test_agents)
        await test_retrieval_tool_integration(results, test_agents)
        await test_discovery_metadata(results, test_agents, test_kbs)
        
        # Final cleanup
        cleanup_registries(logger)
        results.test_passed("Final registry cleanup")
        
    except Exception as e:
        results.test_failed("Test execution", str(e))
    
    finally:
        cleanup_registries(logger)
    
    # Display summary
    success = results.summary()
    
    logger.info(f"\n🔍 Agent-KB Integration Test Details:")
    logger.info(f"   - Test Environment: Direct agent-KB integration")
    logger.info(f"   - Agents Created: {len(test_agents)}")
    logger.info(f"   - Knowledge Bases Created: {len(test_kbs)}")
    logger.info(f"   - Retrieval Tool Integration: Tested")
    logger.info(f"   - Discovery and Metadata: Tested")

    if success:
        logger.info(f"\n🎉 All Agent-KB Integration Tests PASSED!")
        logger.info(f"   Agents can successfully register and use knowledge bases.")
        logger.info(f"   Retrieval tool integration is working correctly.")
        logger.info(f"   Discovery and metadata systems are functional.")
        logger.info(f"   Cross-agent consistency is maintained.")
    else:
        logger.error(f"\n⚠️  Some integration tests FAILED. Review the errors above.")
        logger.error(f"   Check agent-KB registration mechanisms.")
        logger.error(f"   Verify retrieval tool functionality.")
        logger.error(f"   Ensure metadata systems are working.")

    # Test insights
    logger.info(f"\n💡 Integration Insights:")
    if test_kbs:
        logger.info(f"   - KB Types Tested: {', '.join(test_kbs.keys())}")
    if test_agents:
        logger.info(f"   - Agent Types Tested: {', '.join(test_agents.keys())}")
    logger.info(f"   - Global KB Registry: {KnowledgeBase.count()} total KBs")
    logger.info(f"   - Agent Registry: {len(agent_registry)} total agents")

    return success

def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration"""
    logger = logging.getLogger('kb_agent_integration_test')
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
    parser = argparse.ArgumentParser(description='Run Agent Knowledge Base Integration Tests')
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