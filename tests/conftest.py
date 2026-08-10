"""
Updated conftest.py with standardized fixtures using unified test utilities.

This configuration provides consistent, reusable fixtures for all tests
while eliminating duplicate setup code across the test suite.
"""

import asyncio
import contextlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
import time
import types
import types as _types_mod
import uuid
import warnings

import pytest

# Tests inherit only environment variables supplied by the invoking process.
# Never load a developer .env implicitly: it can contain a real tenant database
# identity, and database-backed tests commit writes through both framework and
# direct SQLAlchemy connections. python-dotenv honors this process-wide switch,
# including load_dotenv() calls in imported application and test modules.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

# Prevent botocore from probing EC2 instance metadata during tests.
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

# Pristine snapshot of the code-owned artifact defaults, captured in
# ``pytest_configure`` and restored after every test by the autouse
# ``_restore_artifact_defaults`` fixture. ``None`` until configure runs.
_ARTIFACT_DEFAULTS_BASELINE = None

# Enable the dev-auth bypass for the test process. Admin-gated tests use
# the ``dev|local-dev-user`` short-circuit in
# ``require_tenant_admin_principal`` so they don't need a signed Auth0 token.
# The principal_guards gate makes that short-circuit conditional
# on this env var being truthy in production. Individual tests covering
# the production-gated behaviour monkey-patch
# ``settings.DEV_AUTH_BYPASS`` back to False locally.
os.environ.setdefault("DEV_AUTH_BYPASS", "true")

# Fix __spec__ issue for packages that have problems with Python 3.13
try:
    # List of packages that might have __spec__ issues
    problematic_packages = ["bs4", "faiss", "faiss-cpu"]

    for pkg_name in problematic_packages:
        try:
            pkg = importlib.import_module(pkg_name)
            if not hasattr(pkg, "__spec__") or pkg.__spec__ is None:
                spec = importlib.util.find_spec(pkg_name)
                if spec is not None:
                    pkg.__spec__ = spec
        except ImportError:
            # Package not installed, skip
            continue
        except (AttributeError, RuntimeError):
            # Any other error, skip
            continue
except (ImportError, AttributeError, RuntimeError):
    pass


class _Doc:
    def __init__(self, pages=1):
        self.page_count = pages

    def load_page(self, _idx):
        class _Page:
            def get_pixmap(self, _matrix=None):
                class _PM:
                    def tobytes(self, _fmt="png"):
                        return b"img"

                return _PM()

            def get_text(self):
                return "sample text"

        return _Page()

    def close(self):
        pass


_fitz_mod = _types_mod.ModuleType("fitz")
_fitz_mod.open = lambda *_args, **_kwargs: _Doc(1)
_fitz_mod.Matrix = lambda *_args, **_kwargs: None
sys.modules["fitz"] = _fitz_mod  # PyMuPDF stub
# Only stub aiohttp when import fails, and ensure a proper module-like object
try:
    import aiohttp  # noqa: F401
except ImportError:
    import types as _types

    _aiohttp_stub = _types.ModuleType("aiohttp")
    sys.modules["aiohttp"] = _aiohttp_stub


def _stub_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__spec__ = importlib.machinery.ModuleSpec(name, None)
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


sys.modules.setdefault("bs4", _stub_module("bs4", BeautifulSoup=object))
sys.modules.setdefault(
    "framework.knowledge.sources.url", _stub_module("framework.knowledge.sources.url", UrlKnowledgeSource=object)
)
# Only stub docx if not actually available
try:
    import docx as _docx_check  # noqa: F401
except ImportError:
    sys.modules.setdefault("docx", _stub_module("docx"))
sys.modules.setdefault("faiss", _stub_module("faiss"))
# ChromaDB removed - using pgvector exclusively

# Suppress noisy DeprecationWarnings from SWIG types seen in CI
warnings.filterwarnings(
    "ignore",
    message="builtin type SwigPyPacked has no __module__ attribute",
    category=DeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message="builtin type SwigPyObject has no __module__ attribute",
    category=DeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message="builtin type swigvarlink has no __module__ attribute",
    category=DeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r"urllib3 \(.*\) or chardet \(.*\)/charset_normalizer \(.*\) doesn't match a supported version!",
    module=r"snowflake\.connector\.vendored\.requests",
)

# Pydantic warning filter removed - issue has been fixed by renaming conflicting parameter

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)


from framework.batch import wake_throttle as _wake_throttle  # noqa: E402 — must follow sys.path setup above
from framework.database import connection as _db_connection  # noqa: E402 — must follow sys.path setup above
from framework.utils import (  # noqa: E402 — must follow sys.path setup above
    conversation_serializer as _conversation_serializer,
    detached_run_state as _detached_run_state,
    redis_pool as _redis_pool,
    request_dedup as _request_dedup,
    shared_cache as _shared_cache,
)


# Lazy import to avoid loading framework during pytest collection
def _get_service_registry():
    try:
        from framework.services import ServiceRegistry

        return ServiceRegistry
    except ImportError:
        return None


def _get_test_utils():
    try:
        from tests.utils.unified_test_utils import (
            TestAssertions,
            TestDataBuilders,
            TestServiceFactory,
        )

        return TestAssertions, TestDataBuilders, TestServiceFactory
    except ImportError:
        return None, None, None


# Only import if not causing issues
try:
    ServiceRegistry = _get_service_registry()
    TestAssertions, TestDataBuilders, TestServiceFactory = _get_test_utils()
except (ImportError, RuntimeError, ValueError):
    # If imports fail, create dummy objects
    ServiceRegistry = None
    TestAssertions = None
    TestDataBuilders = None
    TestServiceFactory = None


def _prepare_clean_test_environment() -> None:
    from framework.context.tool_context import clear_context

    clear_context()
    _redis_pool.reset_shared_redis()
    _request_dedup._reset_for_testing()
    _conversation_serializer._reset_for_testing()
    _detached_run_state._reset_for_testing()
    _wake_throttle._reset_for_testing()


def _finish_clean_test_environment() -> None:
    from framework.context.tool_context import clear_context

    clear_context()
    if TestServiceFactory is not None:
        TestServiceFactory.cleanup_test_environment()
    _redis_pool.reset_shared_redis()
    _request_dedup._reset_for_testing()
    _conversation_serializer._reset_for_testing()
    _detached_run_state._reset_for_testing()
    _wake_throttle._reset_for_testing()


async def _close_loop_bound_test_clients() -> None:
    """Close async clients on the event loop that used them."""
    await _redis_pool.close_shared_redis()
    await _shared_cache.close_shared_cache_clients()
    litellm_service = sys.modules.get("framework.llm.litellm_service")
    if litellm_service is not None:
        close_llm_counter_redis = getattr(litellm_service, "close_llm_counter_redis", None)
        if close_llm_counter_redis is not None:
            await close_llm_counter_redis()


if os.getenv("CI_TEST_SHARD") in {"all", "serial"}:

    @pytest.fixture(scope="function", autouse=True)
    async def clean_test_environment(monkeypatch):
        """Isolate process-external clients and dispose loop-bound resources."""
        from config import settings as config_settings

        # Ordinary tests exercise the deterministic local cache/lock fallback.
        # Tests of Redis itself opt in by restoring the configured URL. This
        # prevents sync TestClient portal loops from leaking real connections
        # and prevents stable test IDs from sharing locks/counters across runs.
        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.setattr(config_settings, "REDIS_URL", None)
        litellm_service = sys.modules.get("framework.llm.litellm_service")
        if litellm_service is not None:
            monkeypatch.setattr(litellm_service, "REDIS_URL", None)
        await _close_loop_bound_test_clients()
        _prepare_clean_test_environment()
        yield
        await _close_loop_bound_test_clients()
        _finish_clean_test_environment()
        if _db_connection.get_initialized_tenants():
            await _db_connection.close_database()

else:

    @pytest.fixture(scope="function", autouse=True)
    def clean_test_environment(monkeypatch):
        """Reset process-local state and keep ordinary tests off real Redis."""
        from config import settings as config_settings

        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.setattr(config_settings, "REDIS_URL", None)
        litellm_service = sys.modules.get("framework.llm.litellm_service")
        if litellm_service is not None:
            monkeypatch.setattr(litellm_service, "REDIS_URL", None)
        _prepare_clean_test_environment()
        yield
        _finish_clean_test_environment()
        _db_connection._reset_tenant_registry_for_testing()


async def _knowledge_base_record_exists(kb_id: str, tenant: str | None) -> bool | None:
    """Return whether ``kb_id`` already exists, or ``None`` when the DB is unavailable."""
    if not os.getenv("DATABASE_URL") or not tenant:
        return None

    import sqlalchemy as sa

    from framework.database.connection import get_current_tenant, get_database, set_current_tenant
    from framework.database.migration_models import KnowledgeBaseModel

    previous_tenant = get_current_tenant()
    set_current_tenant(tenant)
    try:
        kb_uuid = uuid.UUID(str(kb_id))
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == kb_uuid))
            return result.scalar_one_or_none() is not None
    except (RuntimeError, OSError, ValueError, ConnectionError, sa.exc.OperationalError, sa.exc.ProgrammingError):
        return None
    finally:
        set_current_tenant(previous_tenant)


@pytest.fixture(scope="function", autouse=True)
async def cleanup_created_knowledge_bases(monkeypatch):
    """Delete tenant KB rows created by a test, even when the test forgets teardown.

    Several integration tests instantiate ``KnowledgeBase`` directly and call
    ``initialize()``, which persists a row through ``save_to_database()``.
    Tracking inserts at that boundary catches those direct call sites without
    requiring every test to remember its own fixture-specific cleanup.
    Existing KBs that are merely updated are not tracked.
    """
    try:
        from framework.database.connection import get_current_tenant, set_current_tenant
        from framework.knowledge import kb_registry
        from framework.knowledge.kb_lifecycle import delete_kb_resources
        from framework.knowledge.knowledge_base import KnowledgeBase
    except ImportError:
        yield
        return

    created_kbs: dict[str, str | None] = {}
    original_save_to_database = KnowledgeBase.save_to_database

    async def tracking_save_to_database(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        tenant = getattr(self, "_tenant", None) or get_current_tenant()
        existed_before = await _knowledge_base_record_exists(str(self.id), tenant)

        kb_id = await original_save_to_database(self, *args, **kwargs)

        if existed_before is False:
            created_kbs[str(kb_id)] = tenant
        return kb_id

    monkeypatch.setattr(KnowledgeBase, "save_to_database", tracking_save_to_database)

    yield

    if not created_kbs:
        return

    previous_tenant = get_current_tenant()
    try:
        for kb_id, tenant in created_kbs.items():
            set_current_tenant(tenant or os.getenv("TENANT") or previous_tenant)
            kb = await KnowledgeBase.load_from_database(kb_id)
            if kb is None:
                registered_kb = kb_registry.get_by_id(kb_id)
                if registered_kb is not None:
                    kb_registry.unregister(kb_id=kb_id, kb_name=registered_kb.name)
                continue
            await delete_kb_resources(kb)
    finally:
        set_current_tenant(previous_tenant)


@pytest.fixture(scope="function", autouse=True)
def _clear_tenant_litellm_credential_cache():
    """Empty the process-wide resolved-credential cache around every test.

    The cache lives for the life of the process, so without this a test that
    resolves credentials for a tenant/model pair would serve them to the next
    test that patches ``resolve_tenant_litellm_credentials`` — the patched
    resolver would never be called and the assertion would fail only for some
    collection orders.
    """
    from framework.services.tenant_llm_service import _credential_cache

    _credential_cache.clear()
    yield
    _credential_cache.clear()


@pytest.fixture(scope="function", autouse=True)
def _clear_agent_artifact_name_cache():
    """Drop the per-(tenant, agent) artifact-name cache around every test.

    It is process-global and keyed on tenant names tests reuse freely
    (``tenant-a``, ``t1``), so an entry written by one test would otherwise
    answer another test's read and make failures collection-order dependent.
    """
    from framework.artifacts import clear_agent_artifact_names_cache

    clear_agent_artifact_names_cache()
    yield
    clear_agent_artifact_names_cache()


@pytest.fixture(scope="function", autouse=True)
def _restore_artifact_defaults():
    """Restore ``_DEFAULTS`` to the pristine discovered baseline after every test.

    Tests legitimately register transient artifact types, and both the AtScale
    demo grants and the stream-middleware helpers mutate real ``ArtifactDefault``
    entries in place (``default_agents.append(...)``, ``supports_streaming = ...``)
    or pop them outright. Without a restore, that state leaks into whichever test
    runs next in the same worker, so an assertion on ``_DEFAULTS[...]`` fails only
    for some collection orders.

    The baseline is captured in ``pytest_configure`` (before collection imports
    any demo module), so it holds only the code-owned artifacts and never a demo
    grant. ``@artifact`` decorators fire exactly once and the ARTIFACT.py modules
    stay cached in ``sys.modules``, so a cleared ``_DEFAULTS`` cannot be rebuilt
    by re-scanning — we restore from the deep copy instead of re-import.
    """
    import copy

    from framework.artifacts.defaults import _DEFAULTS
    from framework.streaming.artifact_parsers import invalidate_artifact_type_caches

    yield

    if _ARTIFACT_DEFAULTS_BASELINE is not None:
        _DEFAULTS.clear()
        _DEFAULTS.update(copy.deepcopy(_ARTIFACT_DEFAULTS_BASELINE))
        invalidate_artifact_type_caches()


@pytest.fixture(scope="function")
def isolated_service_registry():
    """
    Provides a completely isolated service registry for each test.

    Use this when you need to ensure no services are registered initially.
    """
    # Registry is already clean from autouse fixture
    yield ServiceRegistry
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def mock_llm_service():
    """
    Provides a standard mock LLM service with realistic behavior.

    This fixture creates and registers a mock LLM service that simulates
    realistic response patterns without requiring actual API calls.
    """
    services = TestServiceFactory.setup_minimal_test_environment() if TestServiceFactory else None
    yield services["llm_service"]
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def full_test_environment():
    """
    Provides a complete test environment with all standard services.

    Use this for integration tests that need multiple services.
    """
    services = TestServiceFactory.setup_clean_test_environment() if TestServiceFactory else None
    yield services
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def test_data_builder():
    """Provides access to standardized test data builders."""
    return TestDataBuilders if TestDataBuilders else None


@pytest.fixture(scope="function")
def test_assertions():
    """Provides access to standardized test assertions."""
    return TestAssertions if TestAssertions else None


@pytest.fixture(scope="function")
def mock_agent():
    """
    Provides a standard test agent with mock services.

    Use this for tests that need a basic agent setup.
    """
    agent = TestServiceFactory.create_test_agent(name="TestAgent") if TestServiceFactory else None
    yield agent
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def enhanced_mock_llm_service():
    """
    Provides an enhanced mock LLM service with advanced response patterns.

    This fixture creates a more sophisticated mock that can handle
    complex interactions and streaming responses.
    """
    from tests.utils.enhanced_mock_service import EnhancedMockLLMService

    enhanced_service = EnhancedMockLLMService()
    ServiceRegistry.register("llm_service", enhanced_service)
    yield enhanced_service
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def agent_with_tools():
    """
    Provides a test agent pre-configured with common tools.

    Use this for tests that need an agent with tools already registered.
    """
    from framework.agents.agent import Agent
    from framework.registry import tool_registry

    agent = Agent(
        name="AgentWithTools",
        description="Test agent with tools pre-registered",
    )

    # Register common tools
    all_tools = tool_registry.list_all_tools()
    for tool in all_tools[:5]:  # Register first 5 tools for testing
        if not agent.tool_manager.has_tool_id(tool.id):
            agent.tool_manager.register_tool(tool)

    yield agent
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def ensure_tools_loaded():
    """
    Ensures that global tool registry has tools loaded.

    Use this for tests that depend on tools being available in the global registry.
    """
    # Tools are loaded automatically via @tool decorators when modules are imported
    # This fixture simply ensures the tools package is imported
    from framework.registry import tool_registry
    import tools  # noqa: F401

    # Verify tools are available
    tools_list = tool_registry.list_all_tools()
    if not tools_list:
        # Load basic test tools if none available
        from tools.basic.calculator import calculator

        tool_registry.register_tool(calculator._tool)

    yield True
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def event_collector():
    """
    Provides an event collector for capturing and analyzing agent events.

    Use this for tests that need to capture and validate event streams.
    """
    collected_events = []

    async def collect_events(event_stream):
        """Collect events from an async generator."""
        events = []
        async for event in event_stream:
            events.append(event)
            collected_events.append(event)
        return events

    collector = {
        "events": collected_events,
        "collect": collect_events,
        "clear": lambda: collected_events.clear(),
        "count": lambda: len(collected_events),
    }

    yield collector
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def error_tracker():
    """
    Provides an error tracker for testing error conditions.

    Use this for tests that need to track and validate errors.
    """
    import time

    errors = []

    def track_error(error, context=None):
        errors.append({"error": error, "context": context, "timestamp": time.time()})

    tracker = {
        "errors": errors,
        "track": track_error,
        "clear": lambda: errors.clear(),
        "count": lambda: len(errors),
    }

    yield tracker
    # Cleanup handled by autouse fixture


# Test performance monitoring
@pytest.fixture(scope="function")
def performance_monitor():
    """Monitor test performance and resource usage."""
    start_time = time.time()
    start_memory = _get_memory_usage()

    monitor_data = {
        "start_time": start_time,
        "start_memory": start_memory,
        "peak_memory": start_memory,
    }

    yield monitor_data

    end_time = time.time()
    end_memory = _get_memory_usage()

    duration = end_time - start_time
    memory_delta = end_memory - start_memory

    # Log performance data for slow tests
    if duration > 1.0:  # Tests taking longer than 1 second
        print(f"\n⚠️  Slow test detected: {duration:.2f}s")

    if memory_delta > 10 * 1024 * 1024:  # Memory increase > 10MB
        print(f"\n⚠️  High memory usage: +{memory_delta / 1024 / 1024:.1f}MB")


def _get_memory_usage():
    """Get current memory usage (simplified)."""
    try:
        import psutil

        process = psutil.Process(os.getpid())
        return process.memory_info().rss
    except ImportError:
        return 0


# Pytest configuration
def pytest_configure(config):
    """Configure pytest settings."""
    # Snapshot the code-owned artifact defaults before collection imports any
    # test (in particular any demo module whose registration grants extra
    # agents). ``_restore_artifact_defaults`` repopulates ``_DEFAULTS`` from this
    # pristine deep copy after every test.
    global _ARTIFACT_DEFAULTS_BASELINE
    import copy

    from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults

    load_artifact_defaults()
    _ARTIFACT_DEFAULTS_BASELINE = copy.deepcopy(_DEFAULTS)

    # Add custom markers
    config.addinivalue_line("markers", "integration: marks tests as integration tests")
    config.addinivalue_line("markers", "slow: marks tests as slow running")
    config.addinivalue_line("markers", "requires_llm: marks tests that need real LLM service")
    config.addinivalue_line("markers", "unit: marks tests as unit tests")
    config.addinivalue_line("markers", "performance: marks tests as performance tests")
    # Register custom marks used in repo to avoid PytestUnknownMarkWarning
    config.addinivalue_line("markers", "sub_agents: custom mark for sub-agent tests")
    config.addinivalue_line("markers", "streaming: custom mark for streaming tests")


def pytest_runtest_setup(item):
    """Setup for each test run."""
    # Print test start indicator for verbose output
    if item.config.getoption("verbose"):
        print(f"\n🧪 Starting test: {item.name}")


def pytest_runtest_teardown(item, nextitem):  # noqa: ARG001
    """Teardown for each test run."""
    # Ensure complete cleanup between tests
    if TestServiceFactory is not None:
        TestServiceFactory.cleanup_test_environment()


# Test session management
def pytest_sessionstart(session):  # noqa: ARG001
    """Called after the Session object has been created."""
    print("\n🚀 Starting AgentFlow Test Suite")
    print("=" * 60)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Called after whole test run finished."""

    with contextlib.suppress(Exception):
        asyncio.run(_close_loop_bound_test_clients())

    print("\n" + "=" * 60)
    if exitstatus == 0:
        print("✅ All tests passed!")
    else:
        print("❌ Some tests failed.")
    print("🏁 Test suite completed")


@pytest.fixture(scope="function")
async def multi_kb_fixture():
    """
    Creates multiple knowledge bases for testing multi-KB functionality.
    Returns a dict with 'tech', 'business', and 'product' KBs.
    """
    import os
    import tempfile

    from framework.knowledge import kb_registry
    from framework.knowledge.knowledge_base import KnowledgeBase

    # Create temporary test content files
    temp_dir = tempfile.mkdtemp()

    # Tech KB content - longer content to meet chunking requirements
    tech_file = os.path.join(temp_dir, "tech.txt")
    with open(tech_file, "w") as f:
        f.write(
            """
Python is a powerful programming language created by Guido van Rossum in 1991.
It is known for its simple syntax and readability, making it excellent for beginners.
Python supports procedural, object-oriented, and functional programming paradigms.

Machine learning is a subset of artificial intelligence that enables computers
to learn and make decisions from data without explicit programming.
It uses algorithms and statistical models to identify patterns in data.
Popular algorithms include neural networks, decision trees, and random forests.

API stands for Application Programming Interface. It is a set of protocols,
routines, and tools for building software applications.
APIs specify how software components should interact.
RESTful APIs are commonly used in web development for service communication.

Deep learning is a machine learning technique that teaches computers to learn.
It is inspired by the structure and function of the brain's neurons.
Neural networks are computing systems inspired by biological neural networks.
        """.strip()
        )

    # Business KB content - longer content to meet chunking requirements
    business_file = os.path.join(temp_dir, "business.txt")
    with open(business_file, "w") as f:
        f.write(
            """
Sales revenue is important for growth and business sustainability.
Companies must focus on generating consistent revenue streams.
Customer satisfaction drives retention and repeat business.
Satisfied customers are more likely to become brand ambassadors.
Marketing campaigns increase brand awareness effectively.

Customer success ensures customers achieve their desired outcomes
while using your product or service.
It involves proactive engagement, regular check-ins, and value delivery.
Customer onboarding helps new users understand your product.

Business development focuses on identifying new opportunities and
building strategic partnerships to expand market reach.
Effective business development requires understanding market trends.
Strategic planning and execution are essential components.
        """.strip()
        )

    # Product KB content - longer content to meet chunking requirements
    product_file = os.path.join(temp_dir, "product.txt")
    with open(product_file, "w") as f:
        f.write(
            """
Product features enhance user experience and provide value to customers.
Well-designed features solve real user problems and improve satisfaction.
Quality assurance ensures reliability throughout the development lifecycle.
Product roadmap guides development priorities for the team.

Product strategy involves defining the vision, goals, and direction.
It requires understanding market needs, user requirements, and objectives.
Product management encompasses planning, development, and marketing.
User research and feedback collection inform decision-making.

Product analytics provide insights into user behavior and feature usage.
Data-driven product decisions lead to better outcomes.
A/B testing and experimentation help validate hypotheses.
        """.strip()
        )

    # Create knowledge bases
    tech_kb = KnowledgeBase(
        name="test_tech_kb",
        description="Technology knowledge base",
        source_paths=[tech_file],
        tags=["tech", "test"],
    )

    business_kb = KnowledgeBase(
        name="test_business_kb",
        description="Business knowledge base",
        source_paths=[business_file],
        tags=["business", "test"],
    )

    product_kb = KnowledgeBase(
        name="test_product_kb",
        description="Product knowledge base",
        source_paths=[product_file],
        tags=["product", "test"],
    )

    # Register and initialize the knowledge bases
    await kb_registry.register(tech_kb, auto_initialize=True)
    await kb_registry.register(business_kb, auto_initialize=True)
    await kb_registry.register(product_kb, auto_initialize=True)

    kbs = {"tech": tech_kb, "business": business_kb, "product": product_kb}

    yield kbs

    # Cleanup - remove from global registry
    with contextlib.suppress(BaseException):
        kb_registry.clear()

    # Remove temp files
    try:
        import shutil

        shutil.rmtree(temp_dir)
    except OSError:
        pass


@pytest.fixture(scope="function")
async def test_kbs():
    """
    Creates knowledge bases with different search types for testing search features.
    Returns a dict with 'semantic', 'keyword', and 'hybrid' KBs.
    """
    import os
    import tempfile

    from framework.knowledge.knowledge_base import KnowledgeBase

    # Create temporary test content files with different content types
    temp_dir = tempfile.mkdtemp()

    # Technical content for semantic search testing
    semantic_file = os.path.join(temp_dir, "semantic.txt")
    with open(semantic_file, "w") as f:
        f.write(
            """
        Machine learning algorithms analyze data patterns to make predictions.
        Artificial intelligence encompasses various techniques including neural networks and deep learning.
        Natural language processing enables computers to understand human language.
        Computer vision allows machines to interpret visual information from images.
        API authentication ensures secure access to application programming interfaces.
        """
        )

    # Technical keywords content for keyword search testing
    keyword_file = os.path.join(temp_dir, "keyword.txt")
    with open(keyword_file, "w") as f:
        f.write(
            """
        API authentication bearer token authorization
        Error handling HTTP status codes 404 500 200
        Customer support email contact help desk
        Database query SQL SELECT INSERT UPDATE DELETE
        Cache memory storage Redis MongoDB PostgreSQL
        """
        )

    # Mixed content for hybrid search testing
    hybrid_file = os.path.join(temp_dir, "hybrid.txt")
    with open(hybrid_file, "w") as f:
        f.write(
            """
        Machine learning API implementation requires proper authentication and error handling.
        Customer support automation uses natural language processing for intelligent responses.
        Database optimization involves query performance tuning and cache management strategies.
        Authentication error handling should return appropriate HTTP status codes.
        API documentation must include examples of successful and error responses.
        """
        )

    # Create knowledge bases with different search type defaults
    semantic_kb = KnowledgeBase(
        name="test_semantic_kb",
        description="Semantic search knowledge base",
        source_paths=[semantic_file],
        tags=["semantic", "test"],
    )

    keyword_kb = KnowledgeBase(
        name="test_keyword_kb",
        description="Keyword search knowledge base",
        source_paths=[keyword_file],
        tags=["keyword", "test"],
    )

    hybrid_kb = KnowledgeBase(
        name="test_hybrid_kb",
        description="Hybrid search knowledge base",
        source_paths=[hybrid_file],
        tags=["hybrid", "test"],
    )

    # Initialize the knowledge bases
    await semantic_kb.initialize()
    await keyword_kb.initialize()
    await hybrid_kb.initialize()

    test_kbs = {"semantic": semantic_kb, "keyword": keyword_kb, "hybrid": hybrid_kb}

    yield test_kbs

    # Cleanup
    try:
        import shutil

        shutil.rmtree(temp_dir)
    except OSError:
        pass


@pytest.fixture(scope="function")
def results():
    """
    Provides a SearchResultsTracker for search feature tests.
    """
    import logging
    import time

    class SearchResultsTracker:
        """Track search test results with logging and performance monitoring"""

        def __init__(self, logger=None):
            self.passed = 0
            self.failed = 0
            self.errors = []
            self.start_time = time.time()
            self.current_section = ""
            self.search_times = []
            self.logger = logger or logging.getLogger("search_test")

        def start_section(self, section_name: str):
            """Start a new test section."""
            self.current_section = section_name
            self.logger.info(f"🔍 {section_name}")

        def test_passed(self, test_name: str, duration: float = None):
            """Record a passed test."""
            self.passed += 1
            message = f"✅ {test_name}"
            if duration is not None:
                message += f" ({duration:.3f}s)"
            self.logger.info(message)

        def test_failed(self, test_name: str, error: str):
            """Record a failed test."""
            self.failed += 1
            self.errors.append({"test": test_name, "error": error, "section": self.current_section})
            self.logger.error(f"❌ {test_name}: {error}")

        def record_search_time(self, search_name: str, duration: float):
            """Record search timing data."""
            self.search_times.append({"name": search_name, "duration": duration})
            self.logger.debug(f"⏱️  {search_name}: {duration:.3f}s")

    # Get a logger for the test
    logger = logging.getLogger("search_features_test")

    return SearchResultsTracker(logger)


def create_unique_tool_copy(tool_function):
    """
    Create a unique copy of a tool with a new ID for testing.

    This prevents 'Duplicate tool ID' errors when the same tool is used
    across multiple tests or registrations.

    Args:
        tool_function: A function decorated with @tool

    Returns:
        A deep copy of the tool with a unique ID
    """
    import copy
    import uuid

    # Get the original tool instance
    original_tool = tool_function._tool

    # Create a deep copy with unique ID
    tool_copy = copy.deepcopy(original_tool)
    tool_copy._id = str(uuid.uuid4())

    # Make the name unique too to avoid conflicts
    tool_copy.name = f"{tool_copy.name}_{id(tool_copy)}"

    return tool_copy


@pytest.fixture(scope="session")
def sample_files():
    """
    Provides sample file paths for knowledge base testing.

    Returns list of absolute paths to sample documents that exist.
    """
    # Sample files for testing
    sample_file_names = ["sample1.txt", "sample2.md", "sample3.txt"]

    # Get test fixtures directory
    test_files_dir = Path(__file__).parent / "fixtures" / "sample_documents"

    file_paths = []
    for filename in sample_file_names:
        file_path = test_files_dir / filename
        if file_path.exists():
            file_paths.append(str(file_path.absolute()))
        else:
            pytest.fail(f"Required sample file not found: {file_path}")

    if not file_paths:
        pytest.fail("No sample files found for testing")

    return file_paths


@pytest.fixture(scope="function")
async def kb_search(sample_files):
    """
    Provides an initialized KnowledgeBase for search and metadata testing.

    Returns a KnowledgeBase instance configured for testing.
    """
    # Import here to avoid circular imports
    import uuid as _uuid

    from framework.knowledge import kb_registry
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=f"test_search_{_uuid.uuid4().hex[:8]}",
        description="Test search functionality",
        source_paths=sample_files,
    )

    # Initialize the knowledge base
    await kb.initialize()

    yield kb

    # Cleanup after test
    with contextlib.suppress(Exception):
        kb_registry.clear()


# Custom test collection
def pytest_collection_modifyitems(config, items):  # noqa: ARG001
    """Modify test collection to add markers automatically."""
    for item in items:
        item_path = str(item.fspath)

        # Auto-mark integration tests
        if "integration" in item_path:
            item.add_marker(pytest.mark.integration)

        # Auto-mark component tests based on directory so marker filtering is reliable.
        path_parts = Path(item_path).parts
        if "tests" in path_parts and "component" in path_parts:
            item.add_marker(pytest.mark.component)


# Avoid overriding real aiohttp if installed; only stub when missing
try:
    import aiohttp as _aiohttp_real  # noqa: F401
except ImportError:

    class _StubClientSession:
        def __init__(self, *args, **kwargs):
            pass

        async def request(self, *_args, **_kwargs):
            raise RuntimeError("aiohttp is not installed in test environment")

    aiohttp_stub = sys.modules.setdefault("aiohttp", _types_mod.ModuleType("aiohttp"))
    aiohttp_stub.ClientSession = _StubClientSession

# ChromaDB removed - using pgvector exclusively
