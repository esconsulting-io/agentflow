"""
Updated conftest.py with standardized fixtures using unified test utilities.

This configuration provides consistent, reusable fixtures for all tests
while eliminating duplicate setup code across the test suite.
"""

import asyncio
import contextlib
import gc
import importlib.machinery
import importlib.util
import logging
import os
from pathlib import Path
import sys
import types
import types as _types_mod
from urllib.parse import urlsplit, urlunsplit
import uuid
import warnings

import pytest


@pytest.fixture
def caplog(caplog):
    """Capture framework diagnostics even when its logger does not propagate to root."""
    logger = logging.getLogger("agent_framework")
    attached = not logger.propagate and caplog.handler not in logger.handlers
    if attached:
        logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        if attached:
            logger.removeHandler(caplog.handler)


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
            TestServiceFactory,
        )

        return TestAssertions, TestServiceFactory
    except ImportError:
        return None, None


# Only import if not causing issues
try:
    ServiceRegistry = _get_service_registry()
    TestAssertions, TestServiceFactory = _get_test_utils()
except (ImportError, RuntimeError, ValueError):
    # If imports fail, create dummy objects
    ServiceRegistry = None
    TestAssertions = None
    TestServiceFactory = None


def _prepare_clean_test_environment() -> None:
    from framework.context.tool_context import clear_context

    clear_context()
    _redis_pool.reset_shared_redis()
    _request_dedup._reset_for_testing()
    _detached_run_state._reset_for_testing()
    _wake_throttle._reset_for_testing()


def _finish_clean_test_environment() -> None:
    from framework.context.tool_context import clear_context

    clear_context()
    if TestServiceFactory is not None:
        TestServiceFactory.cleanup_test_environment()
    _redis_pool.reset_shared_redis()
    _request_dedup._reset_for_testing()
    _detached_run_state._reset_for_testing()
    _wake_throttle._reset_for_testing()


async def _close_loop_bound_test_clients() -> None:
    """Close async clients on the event loop that used them."""
    await _redis_pool.close_shared_redis()
    await _shared_cache.close_shared_cache_clients()
    vector_module = sys.modules.get("framework.knowledge.vectordb.pgvector_db")
    if vector_module is not None:
        await vector_module.close_shared_pools()
    litellm_service = sys.modules.get("framework.llm.litellm_service")
    if litellm_service is not None:
        close_llm_counter_redis = getattr(litellm_service, "close_llm_counter_redis", None)
        if close_llm_counter_redis is not None:
            await close_llm_counter_redis()
        await litellm_service.close_litellm_request_cache()


if os.getenv("DATABASE_URL"):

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

    async def cleanup(tenant_to_clean: str | None = None) -> None:
        previous_tenant = get_current_tenant()
        try:
            for kb_id, tenant in list(created_kbs.items()):
                if tenant_to_clean is not None and tenant != tenant_to_clean:
                    continue
                set_current_tenant(tenant or os.getenv("TENANT") or previous_tenant)
                kb = await KnowledgeBase.load_from_database(kb_id)
                if kb is None:
                    registered_kb = kb_registry.get_by_id(kb_id)
                    if registered_kb is not None:
                        kb_registry.unregister(kb_id=kb_id, kb_name=registered_kb.name)
                else:
                    await delete_kb_resources(kb)
                del created_kbs[kb_id]
        finally:
            set_current_tenant(previous_tenant)

    yield cleanup
    await cleanup()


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
def _model_catalog_gate_open_for_tests():
    """Open the catalog readiness gate around every test, explicitly.

    ``framework.llm.model_registry._CATALOG_READY`` fails closed in production:
    a process that never ran the ASGI lifespan serves no catalog list. Tests
    exercise the code registry directly, so they opt in here rather than the
    production module carrying a permissive default. A test that means to
    exercise the closed gate calls ``set_model_catalog_ready(False)`` itself,
    and this restores the shared state afterwards so the choice cannot leak
    into whichever test runs next in the same worker.
    """
    from framework.llm.model_registry import set_model_catalog_ready

    set_model_catalog_ready(True)
    yield
    set_model_catalog_ready(True)


@pytest.fixture(scope="function", autouse=True)
def _clear_model_catalog_spec_overrides():
    """Remove catalog specs and the shared catalog snapshot around every test.

    ``set_spec_overrides`` / ``set_catalog_model_specs`` write process-global
    state (``_SPEC_OVERRIDES``, ``_CATALOG_REGISTRY``, ``_OVERRIDE_SNAPSHOT_ID``,
    ``_CATALOG_READY``), so a test that overlays a rate or a context window would
    otherwise serve it to the next test that reads the code registry — and rate
    overlays in particular make a *billing* assertion fail only for some
    collection orders. Fifteen test files were each clearing this by hand;
    clearing it here is what makes those hand-rolled teardowns unnecessary.
    Lifespan tests also populate the catalog singleton's credential inventory;
    retaining it would apply stale entitlements to later tests' model specs.
    """
    from framework.llm.model_catalog import get_model_catalog_service
    from framework.llm.model_registry import clear_spec_overrides

    get_model_catalog_service.cache_clear()
    clear_spec_overrides()
    yield
    clear_spec_overrides()
    get_model_catalog_service.cache_clear()


@pytest.fixture(scope="function", autouse=True)
def _clear_skill_defaults_cache():
    """Rescan skill content per test: tests patch content roots, scanners, and ``enabled_env`` variables."""
    from framework.skills.defaults import clear_skill_defaults_cache

    clear_skill_defaults_cache()
    yield
    clear_skill_defaults_cache()


@pytest.fixture(scope="function", autouse=True)
def _restore_artifact_defaults():
    """Restore ``_DEFAULTS`` to the pristine discovered baseline after every test.

    Tests legitimately register transient artifact types, and stream-middleware
    helpers mutate real ``ArtifactDefault``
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
def full_test_environment():
    """
    Provides a complete test environment with all standard services.

    Use this for integration tests that need multiple services.
    """
    services = TestServiceFactory.setup_clean_test_environment() if TestServiceFactory else None
    yield services
    # Cleanup handled by autouse fixture


@pytest.fixture(scope="function")
def test_assertions():
    """Provides access to standardized test assertions."""
    return TestAssertions if TestAssertions else None


# Pytest configuration
def pytest_configure(config):
    """Configure pytest settings."""
    # Snapshot the code-owned artifact defaults before collection imports any
    # test (in particular any demo module whose registration grants extra
    # agents). ``_restore_artifact_defaults`` repopulates ``_DEFAULTS`` from this
    # pristine deep copy after every test.
    global _ARTIFACT_DEFAULTS_BASELINE
    import copy

    from tests.fixtures.session_database import install_connection_guard, provision_session_database

    # Before collection: test modules read DATABASE_URL/TENANT at import time.
    install_connection_guard()
    provision_session_database(config)

    from agents import register_agent_implementations

    # Import-owned prompt registrations must precede tests that replace their registry.
    register_agent_implementations()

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

    # Budget fixtures share one tenant name ("budget-disposable"), so their Redis
    # user counters share keys and one test's cleanup deletes another's. Postgres
    # state is per-test already; give each xdist worker its own Redis database.
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    redis_url = os.environ.get("BUDGET_TEST_REDIS_URL")
    if worker and redis_url:
        parsed = urlsplit(redis_url)
        database = int(parsed.path.lstrip("/") or 0) + int(worker.removeprefix("gw"))
        os.environ["BUDGET_TEST_REDIS_URL"] = urlunsplit(parsed._replace(path=f"/{database}"))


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


def pytest_unconfigure(config):  # noqa: ARG001
    from tests.fixtures.session_database import drop_session_database

    drop_session_database()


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


def pytest_collection_finish(session):  # noqa: ARG001
    """Exclude the collection-time heap from every later full GC.

    Collecting ``tests/`` imports the application and every test module, leaving
    ~1.6M tracked objects that outlive the session. Each generation-2 collection
    rescans all of them on the thread running the test's event loop; on 2-vCPU
    CI runners that froze the loop for 1-2.4s, long enough to expire armed
    asyncio timeouts (e.g. Redis' 2s connect timeout) in otherwise healthy tests.
    Collecting once and freezing the survivors keeps later full collections
    proportional to what tests allocate.
    """
    gc.collect()
    gc.freeze()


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


@pytest.fixture(scope="function")
def admitted_budget_context(monkeypatch):
    """Admit provider attempts for tests exercising something other than budget.

    Every outbound provider attempt - chat, embedding, rerank - now passes
    through budget admission, which reserves against Postgres and Redis. A unit
    test covering embedder error typing or cache keys has no such backing
    services, so it fails on infrastructure rather than on what it asserts.

    This grants admission without a reservation, which is the same shape
    admission returns when a model carries no priced reservation. Tests that
    assert on budget behaviour itself must not use this - they need the real
    path.

    Deliberately opt-in rather than autouse: a code path that reaches a
    provider without a trusted context is a real defect, and admitting
    everywhere would hide exactly the class of bug this gate exists to catch.
    """
    from framework.budget.context import budget_context_scope
    from framework.budget.providers import tenant_budget_context

    async def _admit_without_reservation(**_kwargs):
        return None

    for module in (
        "framework.llm.litellm_service",
        "framework.knowledge.embedders.litellm_embedder",
    ):
        monkeypatch.setattr(f"{module}.arm_provider_dispatch_accounting", _admit_without_reservation)
        monkeypatch.setattr(f"{module}.require_provider_execution_accounting", lambda **_kwargs: None)

    with budget_context_scope(tenant_budget_context("test-tenant")):
        yield
