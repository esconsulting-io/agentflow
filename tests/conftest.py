"""
Pytest Configuration and Fixtures

This module provides pytest fixtures and configuration for the agentic framework test suite.
It ensures proper test isolation and provides shared setup/teardown functionality.

Key Features:
- Test isolation with function-scoped fixtures
- Mock service setup and teardown
- Performance monitoring
- Error detection and reporting
- Shared test utilities
"""

import pytest
import asyncio
import os
import sys
import time
from typing import Dict, Any, List, Optional
from unittest.mock import Mock, patch

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Framework imports
from framework.services import ServiceRegistry
from framework.models.executable import Event, EventType
from tests.utils.enhanced_test_validators import AssertionHelper
from tests.utils.mock_services import MockLLMService


@pytest.fixture(scope="function")
def isolated_service_registry():
    """
    Provides an isolated service registry for each test.
    
    This fixture ensures that each test gets a fresh service registry
    without interference from other tests.
    """
    # Clear any existing registry
    ServiceRegistry.clear()
    
    # Create fresh registry for this test
    registry = ServiceRegistry()
    
    yield registry
    
    # Clean up after test
    ServiceRegistry.clear()


@pytest.fixture(scope="function")
def mock_llm_service():
    """
    Provides a mock LLM service with realistic behavior.
    
    This fixture creates a mock LLM service that simulates realistic
    response patterns without requiring actual API calls.
    """
    service = MockLLMService()
    
    # Register the mock service
    ServiceRegistry.register("llm", service)
    
    yield service
    
    # Clean up - clear all services to ensure clean state
    ServiceRegistry.clear()


@pytest.fixture(scope="function")
def enhanced_mock_llm_service():
    """
    Provides an enhanced mock LLM service with advanced features.
    
    This fixture creates a more sophisticated mock that includes:
    - Realistic response delays
    - Parameter validation
    - Error simulation
    - Performance metrics
    """
    class EnhancedMockLLMService:
        def __init__(self):
            self.call_count = 0
            self.total_tokens = 0
            self.response_times = []
            self.errors_simulated = []
        
        def generate_response(self, messages, **kwargs):
            """Generate mock response with realistic behavior."""
            self.call_count += 1
            start_time = time.time()
            
            # Simulate processing delay
            import random
            delay = random.uniform(0.1, 0.5)
            time.sleep(delay)
            
            # Extract last message content
            last_message = messages[-1] if messages else {"content": ""}
            content = last_message.get("content", "")
            
            # Generate appropriate response based on content
            if "calculate" in content.lower() or "math" in content.lower():
                # Math-related response
                if "5 + 3" in content:
                    response = "The calculation 5 + 3 equals 8."
                elif "10 * 4" in content:
                    response = "The calculation 10 * 4 equals 40."
                else:
                    response = "I can help with mathematical calculations."
            elif "weather" in content.lower():
                response = "I can help you check the weather for any city."
            elif "error" in content.lower():
                # Simulate error response
                response = "I encountered an error processing your request."
            else:
                response = f"I understand you're asking about: {content[:100]}..."
            
            execution_time = time.time() - start_time
            self.response_times.append(execution_time)
            
            return {
                "content": response,
                "status": "success",
                "metadata": {
                    "model": "mock-gpt-4",
                    "tokens_used": len(response.split()),
                    "execution_time": execution_time
                }
            }
        
        async def agenerate_response(self, messages, **kwargs):
            """Async version of generate_response."""
            return self.generate_response(messages, **kwargs)
        
        async def create_chat_completion(
            self,
            messages: list[dict],
            model: str,
            temperature: float,
            stream: bool = True,
            tools: Optional[List[Dict]] = None,
            tool_choice: str = "auto",
            response_format: Optional[Dict[str, str]] = None,
            context: Optional[Any] = None,
        ):
            """Mock implementation of create_chat_completion that returns a stream generator."""
            from types import SimpleNamespace
            import json
            import random
            
            self.call_count += 1
            start_time = time.time()
            
            # Simulate processing delay
            delay = random.uniform(0.1, 0.3)
            await asyncio.sleep(delay)
            
            # Extract last message content
            last_message = messages[-1] if messages else {"content": ""}
            content = last_message.get("content", "")
            
            # Generate appropriate response based on content
            if "calculate" in content.lower() or "math" in content.lower():
                # Math-related response - return tool call
                if tools:
                    # Create a mock tool call response
                    
                    # Find a calculator tool if available
                    calculator_tool = None
                    for tool in tools:
                        tool_name = tool.get("function", {}).get("name", "")
                        if "calculator" in tool_name.lower() or "math" in tool_name.lower():
                            calculator_tool = tool
                            break
                    
                    if calculator_tool:
                        # Return tool call
                        tool_call = SimpleNamespace(
                            id=f"call_calculator_{self.call_count}",
                            function=SimpleNamespace(
                                name=calculator_tool["function"]["name"],
                                arguments=json.dumps({"operation": "add", "a": 5, "b": 3})
                            )
                        )
                        
                        # Create streaming response with tool call
                        async def tool_call_stream():
                            # First chunk with tool call
                            delta = SimpleNamespace()
                            delta.content = None  # Always set content attribute
                            delta.tool_calls = [tool_call]
                            
                            choice = SimpleNamespace()
                            choice.delta = delta
                            choice.finish_reason = None
                            
                            chunk = SimpleNamespace()
                            chunk.choices = [choice]
                            
                            yield chunk
                            
                            # Final chunk
                            final_delta = SimpleNamespace()
                            final_delta.content = None
                            final_delta.tool_calls = None
                            
                            final_choice = SimpleNamespace()
                            final_choice.delta = final_delta
                            final_choice.finish_reason = "tool_calls"
                            
                            final_chunk = SimpleNamespace()
                            final_chunk.choices = [final_choice]
                            
                            yield final_chunk
                        
                        return tool_call_stream()
            
            # Default text response
            response_text = f"I understand you're asking about: {content[:100]}..."
            
            # Create streaming response
            async def text_stream():
                # Stream the response character by character
                for i, char in enumerate(response_text):
                    # Create proper mock objects with the right structure
                    delta = SimpleNamespace()
                    delta.content = char
                    delta.tool_calls = None  # Always set tool_calls attribute
                    
                    choice = SimpleNamespace()
                    choice.delta = delta
                    choice.finish_reason = None
                    
                    chunk = SimpleNamespace()
                    chunk.choices = [choice]
                    
                    yield chunk
                    
                    # Small delay between characters
                    await asyncio.sleep(0.01)
                
                # Final chunk
                final_delta = SimpleNamespace()
                final_delta.content = None
                final_delta.tool_calls = None
                
                final_choice = SimpleNamespace()
                final_choice.delta = final_delta
                final_choice.finish_reason = "stop"
                
                final_chunk = SimpleNamespace()
                final_chunk.choices = [final_choice]
                
                yield final_chunk
            
            execution_time = time.time() - start_time
            self.response_times.append(execution_time)
            
            return text_stream()
        
        def get_stats(self):
            """Get service statistics."""
            return {
                "call_count": self.call_count,
                "total_tokens": self.total_tokens,
                "avg_response_time": sum(self.response_times) / len(self.response_times) if self.response_times else 0,
                "errors_simulated": len(self.errors_simulated)
            }
    
    service = EnhancedMockLLMService()
    ServiceRegistry.register("llm_service", service)
    
    yield service
    
    # Clean up - clear all services to ensure clean state
    ServiceRegistry.clear()


@pytest.fixture(scope="function")
def test_assertion_helper():
    """
    Provides the enhanced test assertion helper.
    
    This fixture provides access to the enhanced validation utilities
    for stronger test assertions.
    """
    return AssertionHelper()


@pytest.fixture(scope="function")
def performance_monitor():
    """
    Provides performance monitoring for tests.
    
    This fixture tracks test execution times and resource usage.
    """
    class PerformanceMonitor:
        def __init__(self):
            self.start_time = None
            self.end_time = None
            self.metrics = {}
        
        def start(self):
            """Start performance monitoring."""
            self.start_time = time.time()
        
        def stop(self):
            """Stop performance monitoring."""
            self.end_time = time.time()
            if self.start_time is not None:
                self.metrics["execution_time"] = self.end_time - self.start_time
        
        def get_execution_time(self):
            """Get execution time in seconds."""
            return self.metrics.get("execution_time", 0)
        
        def assert_performance(self, max_time: float = 30.0):
            """Assert that performance is within acceptable bounds."""
            execution_time = self.get_execution_time()
            assert execution_time <= max_time, f"Test took too long: {execution_time}s > {max_time}s"
    
    monitor = PerformanceMonitor()
    monitor.start()
    
    yield monitor
    
    monitor.stop()


@pytest.fixture(scope="function")
def event_collector():
    """
    Provides event collection utilities for testing.
    
    This fixture helps collect and validate event sequences during tests.
    """
    class EventCollector:
        def __init__(self):
            self.events = []
        
        async def collect_events(self, async_iterator):
            """Collect events from async iterator."""
            self.events.clear()
            async for event in async_iterator:
                self.events.append(event)
            return self.events
        
        def get_events(self):
            """Get collected events."""
            return self.events
        
        def get_events_by_type(self, event_type: str):
            """Get events filtered by type."""
            return [e for e in self.events if getattr(e, 'type', None) == event_type]
        
        def assert_event_sequence(self, expected_types: List[str]):
            """Assert that events match expected sequence."""
            actual_types = [getattr(e, 'type', 'unknown') for e in self.events]
            assert actual_types == expected_types, f"Event sequence mismatch: {actual_types} != {expected_types}"
    
    return EventCollector()


@pytest.fixture(scope="function")
def temp_test_files(tmp_path):
    """
    Provides temporary test files for file-based tests.
    
    This fixture creates temporary files that are automatically cleaned up.
    """
    test_files = {}
    
    # Create sample test files
    test_files["sample.txt"] = tmp_path / "sample.txt"
    test_files["sample.txt"].write_text("This is a sample text file for testing.")
    
    test_files["data.json"] = tmp_path / "data.json"
    test_files["data.json"].write_text('{"key": "value", "number": 42}')
    
    yield test_files
    
    # Files are automatically cleaned up by tmp_path


@pytest.fixture(scope="session")
def test_config():
    """
    Provides test configuration settings.
    
    This fixture provides configuration settings that are shared across tests.
    """
    return {
        "timeout": 30.0,
        "max_retries": 3,
        "performance_threshold": 10.0,
        "mock_delays": True,
        "verbose_logging": False,
        "enable_performance_monitoring": True
    }


# Pytest hooks for enhanced test reporting
def pytest_runtest_setup(item):
    """Setup hook called before each test."""
    # Clear any global state
    if hasattr(item, 'function'):
        print(f"\n🧪 Starting test: {item.function.__name__}")


def pytest_runtest_teardown(item, nextitem):
    """Teardown hook called after each test."""
    # Clean up any remaining state
    ServiceRegistry.clear()
    
    if hasattr(item, 'function'):
        print(f"✅ Completed test: {item.function.__name__}")


# Custom pytest markers are defined in pytest_configure function below


# Pytest configuration
def pytest_configure(config):
    """Configure pytest with custom markers."""
    config.addinivalue_line("markers", "slow: marks tests as slow (deselect with '-m \"not slow\"')")
    config.addinivalue_line("markers", "integration: marks tests as integration tests")
    config.addinivalue_line("markers", "unit: marks tests as unit tests")
    config.addinivalue_line("markers", "performance: marks tests as performance tests")


# Async test utilities
@pytest.fixture(scope="function")
def event_loop():
    """Create an event loop for async tests."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# Error handling fixtures
@pytest.fixture(scope="function")
def error_tracker():
    """
    Provides error tracking for tests.
    
    This fixture helps track and validate errors during test execution.
    """
    class ErrorTracker:
        def __init__(self):
            self.errors = []
            self.warnings = []
        
        def add_error(self, error: Exception, context: str = ""):
            """Add an error to the tracker."""
            self.errors.append({"error": error, "context": context})
        
        def add_warning(self, warning: str, context: str = ""):
            """Add a warning to the tracker."""
            self.warnings.append({"warning": warning, "context": context})
        
        def assert_no_errors(self):
            """Assert that no errors were tracked."""
            assert len(self.errors) == 0, f"Unexpected errors: {self.errors}"
        
        def assert_expected_errors(self, expected_count: int):
            """Assert that expected number of errors were tracked."""
            assert len(self.errors) == expected_count, f"Expected {expected_count} errors, got {len(self.errors)}"
        
        def get_error_summary(self):
            """Get summary of tracked errors."""
            return {
                "error_count": len(self.errors),
                "warning_count": len(self.warnings),
                "errors": self.errors,
                "warnings": self.warnings
            }
    
    return ErrorTracker()


@pytest.fixture(scope="function")
def results():
    """
    Provides a unified TestResults fixture for knowledge base tests.
    
    This fixture creates a _TestResults instance that tracks test progress
    and results for both fundamental and search feature tests.
    """
    import time
    import logging
    from typing import Optional
    
    class _TestResults:
        """Track test results with logging support and optional performance monitoring"""
        
        def __init__(self, logger: logging.Logger):
            self.passed = 0
            self.failed = 0
            self.errors = []
            self.start_time = time.time()
            self.current_section = ""
            self.search_times = []  # For search tests
            self.logger = logger
        
        def start_section(self, section_name: str):
            self.current_section = section_name
            self.logger.info(f"\n{'='*60}")
            self.logger.info(f"🔍 {section_name}")
            self.logger.info(f"{'='*60}")
        
        def test_passed(self, test_name: str, duration: Optional[float] = None):
            self.passed += 1
            duration_str = f" ({duration:.3f}s)" if duration else ""
            self.logger.info(f"✅ {test_name}{duration_str}")
        
        def test_failed(self, test_name: str, error: str):
            self.failed += 1
            error_msg = f"{self.current_section} - {test_name}: {error}"
            self.errors.append(error_msg)
            self.logger.error(f"❌ {test_name}: {error}")
        
        def record_search_time(self, search_type: str, duration: float):
            """Record search performance for search tests"""
            self.search_times.append((search_type, duration))
        
        def summary(self) -> bool:
            duration = time.time() - self.start_time
            self.logger.info(f"\n{'='*70}")
            self.logger.info(f"📊 Knowledge Base Test Summary")
            self.logger.info(f"{'='*70}")
            self.logger.info(f"✅ Passed: {self.passed}")
            self.logger.info(f"❌ Failed: {self.failed}")
            self.logger.info(f"⏱️  Duration: {duration:.2f}s")
            self.logger.info(f"📈 Success Rate: {(self.passed/(self.passed+self.failed)*100):.1f}%")
            
            if self.search_times:
                self.logger.info(f"\n⚡ Search Performance:")
                for search_type, search_duration in self.search_times:
                    self.logger.info(f"   {search_type}: {search_duration:.3f}s")
            
            if self.errors:
                self.logger.error(f"\n🔍 Errors:")
                for error in self.errors:
                    self.logger.error(f"  - {error}")
            
            return self.failed == 0
    
    # Create logger for the test results
    logger = logging.getLogger("test_results")
    logger.setLevel(logging.INFO)
    
    # Create console handler if it doesn't exist
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter('%(message)s')
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    
    return _TestResults(logger)


@pytest.fixture(scope="function")
def sample_files():
    """
    Provides sample files for knowledge base tests.
    
    This fixture returns a list of sample file paths for testing
    knowledge base functionality.
    """
    from pathlib import Path
    
    # Test data paths
    TEST_FILES_DIR = Path(__file__).parent / "fixtures" / "sample_documents"
    SAMPLE_FILES = ["sample1.txt", "sample2.md", "sample3.txt"]
    
    file_paths = []
    for filename in SAMPLE_FILES:
        file_path = TEST_FILES_DIR / filename
        if file_path.exists():
            file_paths.append(str(file_path.absolute()))
        else:
            # Create a minimal sample file if it doesn't exist
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(f"Sample content for {filename}\n\nThis is test content for knowledge base testing.")
            file_paths.append(str(file_path.absolute()))
    
    return file_paths


@pytest.fixture(scope="function")
def test_files():
    """
    Create temporary test files for multi-KB search testing.
    Returns dict with file paths.
    """
    import tempfile
    import os
    
    # Create temporary files with distinct content
    temp_files = []
    test_files_dict = {}
    
    try:
        # Tech content
        tech_content = """
        Artificial Intelligence and Machine Learning Guide
        
        Machine learning is a subset of artificial intelligence that enables computers to learn and improve from experience without being explicitly programmed. Key concepts include:
        
        - Supervised Learning: Training models with labeled data
        - Unsupervised Learning: Finding patterns in unlabeled data  
        - Deep Learning: Neural networks with multiple layers
        - Natural Language Processing: AI for understanding text
        - Computer Vision: AI for understanding images
        
        Popular algorithms include:
        - Linear Regression for prediction
        - Decision Trees for classification
        - Neural Networks for complex patterns
        - Support Vector Machines for classification
        """
        
        # Business content  
        business_content = """
        Business Operations and Customer Success Guide
        
        Customer success is a business methodology focused on helping customers achieve their desired outcomes while using your product or service. Key principles include:
        
        - Onboarding: Guiding new customers to initial value
        - Adoption: Ensuring customers use key features
        - Retention: Keeping customers engaged long-term
        - Expansion: Growing revenue from existing customers
        - Advocacy: Turning customers into promoters
        
        Best practices include:
        - Regular health score monitoring
        - Proactive outreach and support
        - Data-driven decision making
        - Cross-functional collaboration
        """
        
        # Product content
        product_content = """
        Product Development and Management Guide
        
        Product management is the practice of strategically driving the development, market launch, and continuous support of a product. Core responsibilities include:
        
        - Market research and competitive analysis
        - Product strategy and roadmap planning
        - Feature prioritization and requirement gathering
        - Cross-functional team coordination
        - User feedback collection and analysis
        - Performance metrics and KPI tracking
        
        Key frameworks include:
        - Agile and Scrum methodologies
        - OKRs for goal setting
        - Jobs-to-be-Done theory
        - Design thinking principles
        """
        
        # Create temporary files
        for name, content in [("tech", tech_content), ("business", business_content), ("product", product_content)]:
            temp_file = tempfile.NamedTemporaryFile(mode='w', suffix=f'_{name}_test.txt', delete=False)
            temp_file.write(content)
            temp_file.close()
            temp_files.append(temp_file.name)
            test_files_dict[name] = temp_file.name
        
        yield test_files_dict
        
    finally:
        # Remove temporary files
        for temp_file in temp_files:
            try:
                os.unlink(temp_file)
            except:
                pass


@pytest.fixture(scope="function")
async def tech_kb(test_files):
    """Create and return a tech knowledge base for testing."""
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    kb = KnowledgeBase(
        name="tech_knowledge",
        description="Technology and AI knowledge base",
        source_paths=[test_files["tech"]],
        search_type="semantic",
        top_k=5,
        similarity_threshold=0.3,
        tags=["technology", "ai", "ml"]
    )
    
    await kb.initialize()
    await KnowledgeBase.register(kb)
    
    yield kb
    
    # Cleanup
    try:
        KnowledgeBase.clear()
    except:
        pass


@pytest.fixture(scope="function")
async def business_kb(test_files):
    """Create and return a business knowledge base for testing."""
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    kb = KnowledgeBase(
        name="business_knowledge",
        description="Business and customer success knowledge base",
        source_paths=[test_files["business"]],
        search_type="hybrid",
        top_k=5,
        similarity_threshold=0.3,
        tags=["business", "customer", "success"]
    )
    
    await kb.initialize()
    await KnowledgeBase.register(kb)
    
    yield kb
    
    # Cleanup
    try:
        KnowledgeBase.clear()
    except:
        pass


@pytest.fixture(scope="function") 
async def product_kb(test_files):
    """Create and return a product knowledge base for testing."""
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    kb = KnowledgeBase(
        name="product_knowledge",
        description="Product management knowledge base",
        source_paths=[test_files["product"]],
        search_type="keyword",
        top_k=5,
        similarity_threshold=0.3,
        tags=["product", "management", "development"]
    )
    
    await kb.initialize()
    await KnowledgeBase.register(kb)
    
    yield kb
    
    # Cleanup
    try:
        KnowledgeBase.clear()
    except:
        pass


@pytest.fixture(scope="function")
def multi_kb_fixture():
    """
    Creates multiple knowledge bases with different content for multi-KB search testing.
    
    This fixture creates three KBs with distinct content:
    - Tech KB: AI/ML content
    - Business KB: Customer success content  
    - Product KB: Product management content
    
    This is specifically designed to test multi-KB search functionality.
    """
    from framework.knowledge.knowledge_base import KnowledgeBase
    from framework.agents.agent import Agent
    import tempfile
    import os
    import asyncio
    
    # Import the new AgentRegistry class from main
    import sys
    import os
    # Add main.py directory to path
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from main import AgentRegistry
    
    # Simple test agent class
    class _TestAgent(Agent):
        def __init__(self, name):
            super().__init__(name=name, description=f"Test agent: {name}")
            
        def list_knowledge_bases(self):
            # Return all registered KB names
            return [kb.name for kb in KnowledgeBase.get_all()]
    
    async def _create_kbs():
        # Clear any existing KBs first
        KnowledgeBase.clear()
        
        # Create a new agent registry for this test
        test_agent_registry = AgentRegistry()
        
        # Create and register a test agent
        test_agent = _TestAgent("MasterAgent")
        test_agent_registry.register(test_agent)
        
        # Create temporary files with distinct content
        temp_files = []
        kbs = {}
        
        try:
            # Tech content
            tech_content = """
            Machine Learning and Artificial Intelligence Guide
            
            Machine learning algorithms enable computers to learn patterns from data.
            Popular techniques include neural networks, decision trees, and clustering.
            Deep learning uses multi-layer neural networks for complex pattern recognition.
            Natural language processing helps computers understand human language.
            """
            
            # Business content  
            business_content = """
            Customer Success and Business Operations Guide
            
            Customer success focuses on helping clients achieve their goals.
            Key activities include onboarding, adoption tracking, and retention strategies.
            Business metrics include customer lifetime value and churn rates.
            Proactive support and regular health checks improve customer satisfaction.
            """
            
            # Product content
            product_content = """
            Product Management and Development Guide
            
            Product strategy involves market research and competitive analysis.
            Feature prioritization requires understanding user needs and business value.
            Agile development methodologies enable iterative product improvement.
            User feedback loops help validate product decisions and roadmap planning.
            """
            
            # Create temporary files
            for name, content in [("tech", tech_content), ("business", business_content), ("product", product_content)]:
                temp_file = tempfile.NamedTemporaryFile(mode='w', suffix=f'_{name}_kb.txt', delete=False)
                temp_file.write(content)
                temp_file.close()
                temp_files.append(temp_file.name)
                
                # Create KB
                kb = KnowledgeBase(
                    name=f"test_{name}_kb",
                    description=f"Test {name} knowledge base",
                    source_paths=[temp_file.name],
                    search_type="hybrid",
                    top_k=5,
                    similarity_threshold=0.3,
                    tags=[name, "test"]
                )
                
                await kb.initialize()
                await KnowledgeBase.register(kb)
                kbs[name] = kb
            
            return kbs, temp_files
            
        except Exception as e:
            # Cleanup on error
            for temp_file in temp_files:
                try:
                    os.unlink(temp_file)
                except:
                    pass
            KnowledgeBase.clear()
            # No need to clear agent registry - using local test instance
            raise e
    
    # Run the async creation
    kbs, temp_files = asyncio.run(_create_kbs())
    
    try:
        yield kbs
        
    finally:
        # Cleanup
        try:
            KnowledgeBase.clear()
            # No need to clear agent registry - using local test instance
        except:
            pass
        
        # Remove temporary files
        for temp_file in temp_files:
            try:
                os.unlink(temp_file)
            except:
                pass


@pytest.fixture(scope="function")
async def kb_search(sample_files):
    """
    Creates a specific knowledge base for stats and metadata testing.
    
    This fixture creates the exact knowledge base expected by test_stats_metadata
    with the specific configuration it expects.
    """
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    # Create the specific KB that test_stats_metadata expects
    kb = KnowledgeBase(
        name="test_search_final",
        description="Test search functionality",
        source_paths=sample_files,
        search_type="semantic",
        top_k=3,
        similarity_threshold=0.3
    )
    
    # Initialize the knowledge base
    await kb.initialize()
    
    yield kb
    
    # Cleanup
    try:
        KnowledgeBase.clear()
    except:
        pass


@pytest.fixture(scope="function") 
async def test_kbs(sample_files):
    """
    Creates test knowledge bases for search feature testing.
    
    This fixture creates semantic, keyword, and hybrid knowledge bases
    using the sample files for comprehensive search testing.
    """
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    # Create different types of knowledge bases
    kbs = {}
    
    # Semantic search KB
    kbs["semantic"] = KnowledgeBase(
        name="test_semantic_search",
        description="Test semantic search functionality",
        source_paths=sample_files,
        search_type="semantic",
        top_k=5,
        similarity_threshold=0.3
    )
    
    # Keyword search KB
    kbs["keyword"] = KnowledgeBase(
        name="test_keyword_search", 
        description="Test keyword search functionality",
        source_paths=sample_files,
        search_type="keyword",
        top_k=5,
        similarity_threshold=0.3
    )
    
    # Hybrid search KB
    kbs["hybrid"] = KnowledgeBase(
        name="test_hybrid_search",
        description="Test hybrid search functionality", 
        source_paths=sample_files,
        search_type="hybrid",
        top_k=5,
        similarity_threshold=0.3
    )
    
    # Initialize all knowledge bases
    for kb_type, kb in kbs.items():
        await kb.initialize()
    
    yield kbs
    
    # Cleanup
    try:
        KnowledgeBase.clear()
    except:
        pass


@pytest.fixture(scope="function")
def ensure_tools_loaded():
    """
    Ensure all tools are loaded and registered in the test environment.
    This fixture loads all tool modules to trigger @tool decorator registrations,
    which is necessary for capability tools like planning to be available.
    """
    # Load all tool modules to trigger decorators
    from core.startup import load_modules
    from framework.logging.enhanced_logger import get_logger
    logger = get_logger()
    
    try:
        load_modules("tools")
        load_modules("tools.internal")
        load_modules("tools.salesforce")
        load_modules("tools.basic")
        load_modules("tools.data")
        load_modules("tools.research")
        load_modules("tools.snowflake")
        
        # Verify planning tool is available
        from framework.registry import global_tool_registry
        all_tools = global_tool_registry.list_all_tools()
        planning_tool = next((tool for tool in all_tools if tool.name == "planning"), None)
        
        if planning_tool:
            logger.debug(f"Planning tool loaded successfully: {planning_tool.name} (ID: {planning_tool.id})")
        else:
            logger.warning("Planning tool not found in global registry after loading modules")
            
    except Exception as e:
        logger.error(f"Failed to load tool modules: {e}")
        
    yield
    
    # No cleanup needed - tools remain in global registry for test session


@pytest.fixture(scope="function")
def agent_with_tools(isolated_service_registry, ensure_tools_loaded):
    """
    Create a test agent with all capability tools properly registered.
    This fixture ensures tools are loaded and creates an agent with capabilities enabled.
    """
    from framework.agents.agent import Agent
    from framework.services import ServiceRegistry
    from tests.utils.enhanced_mock_service import EnhancedMockLLMService
    from framework.logging.enhanced_logger import get_logger
    logger = get_logger()
    
    # Create mock LLM service
    mock_llm = EnhancedMockLLMService()
    ServiceRegistry.register("llm_service", mock_llm)
    
    # Create agent with all capabilities enabled
    agent = Agent(
        name="TestAgent",
        description="Test agent with all capabilities",
        enable_planning=True,
        enable_reasoning=True,
        enable_reflection=True,
        enable_retrieval=True
    )
    
    # Manually register tools from global registry if needed
    from framework.registry import global_tool_registry
    
    # Get planning tool specifically
    all_tools = global_tool_registry.list_all_tools()
    planning_tool = next((tool for tool in all_tools if tool.name == "planning"), None)
    
    if planning_tool:
        # Register planning tool with agent if not already registered
        if not agent.tool_manager.has_tool_id(planning_tool.id):
            agent.tool_manager.register_tool(planning_tool)
            logger.debug(f"Manually registered planning tool with test agent")
    
    yield agent
    
    # No cleanup needed