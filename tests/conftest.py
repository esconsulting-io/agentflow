"""
Updated conftest.py with standardized fixtures using unified test utilities.

This configuration provides consistent, reusable fixtures for all tests
while eliminating duplicate setup code across the test suite.
"""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import functools
import gc
import importlib.util
import logging
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit
import uuid

import pytest
import pytest_asyncio

# Collection imports the application and every selected test module: over a million objects that live as long as the
# process. The collector would walk them again and again, a fifth of a worker's CPU before its first test, and free next
# to nothing. ``_resume_garbage_collection`` ends this. A threshold of 0 holds even when a test module imports
# ``main.py``, which calls ``gc.enable()``.
_GC_THRESHOLD = gc.get_threshold()
gc.set_threshold(0)

# ``api_client``, ``act_as``, ``app_dependency_overrides``, ``admin_principal``, ``member_principal``;
# ``dev_auth_bypass``.
pytest_plugins = ["tests.fixtures.api_client", "tests.fixtures.dev_auth_bypass", "tests.fixtures.prerequisites"]

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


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

# OpenBLAS reads its thread count once, when numpy loads it, and defaults to one spinning thread per core. The tests'
# matrices are tiny, so those threads only take cores from the other pytest workers: five times the CPU per forecast.
for _blas_threads in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
    os.environ.setdefault(_blas_threads, "1")

# LiteLLM fetches its model cost map from GitHub at import unless told to use the bundled copy.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# tiktoken downloads BPE files from openaipublic on a cold cache, which the hermetic tiers block. Point it at the
# encodings litellm ships in its wheel (pinned by uv.lock; tiktoken verifies each file's sha256 on read). Both
# variables are set so importing litellm later does not redirect the cache. Located without importing litellm.
_LITELLM_ROOT = Path(importlib.util.find_spec("litellm").submodule_search_locations[0])
_TIKTOKEN_CACHE = str(_LITELLM_ROOT / "litellm_core_utils" / "tokenizers")
os.environ["TIKTOKEN_CACHE_DIR"] = _TIKTOKEN_CACHE
os.environ["CUSTOM_TIKTOKEN_CACHE_DIR"] = _TIKTOKEN_CACHE

# Pristine snapshot of the code-owned artifact defaults, captured in
# ``pytest_configure`` and restored after every test by the autouse
# ``_restore_artifact_defaults`` fixture. ``None`` until configure runs.
_ARTIFACT_DEFAULTS_BASELINE = None

# The dev-auth bypass is off for the test process, whatever the invoking shell sets: with it on, every
# unauthenticated request is the local developer, a tenant admin, and a route missing its permission check
# passes. Tests act as explicit principals (tests/fixtures/api_client.py); a test of the bypass itself
# requests the ``dev_auth_bypass`` fixture (tests/fixtures/dev_auth_bypass.py). AF-6/dev-auth-bypass.
os.environ.setdefault("LOCAL_DEVELOPMENT", "true")
os.environ.pop("DEV_AUTH_BYPASS", None)

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)


def _reset_loaded_runtime_state() -> None:
    """A module first imported by a test starts clean; reset it if it exists by teardown."""
    context = sys.modules.get("agentflow_core.context.tool_context")
    if context is not None:
        context.clear_context()
    for name, reset in (
        ("agentflow_core.utils.redis_pool", "reset_shared_redis"),
        ("agentflow_core.execution.request_lock", "_reset_for_testing"),
        ("agentflow_core.execution.detached_run_state", "_reset_for_testing"),
    ):
        module = sys.modules.get(name)
        if module is not None:
            getattr(module, reset)()


def _prepare_clean_test_environment() -> None:
    _reset_loaded_runtime_state()


def _finish_clean_test_environment() -> None:
    _reset_loaded_runtime_state()
    registry = sys.modules.get("agentflow_core.utils.service_registry")
    if registry is not None:
        registry.ServiceRegistry.clear()


async def _close_loop_bound_test_clients() -> None:
    """Close async clients on the event loop that used them."""
    async with AsyncExitStack() as clients:
        for module_name, close in (
            ("agentflow_core.llm.http_client", "close_shared_http_client"),
            ("agentflow_core.llm.counter_redis", "close_llm_counter_redis"),
            ("agentflow_core.utils.redis_pool", "close_shared_redis"),
        ):
            module = sys.modules.get(module_name)
            if module is not None:
                clients.push_async_callback(getattr(module, close))


async def _stop_leftover_background_tasks() -> None:
    """End fire-and-forget work before the database closes, as the application's shutdown does.

    Left to the loop's own close, a cancelled task that settles its run reopens the tenant registry, whose new
    reaper then outlives the loop and fails the next test's teardown.
    """
    module = sys.modules.get("agentflow_core.utils.async_tasks")
    if module is not None:
        await module.drain_background_tasks(timeout=0)


async def _close_initialized_test_database() -> None:
    database = sys.modules.get("agentflow_core.database.connection")
    # Fixtures may detach their final tenant while the registry reaper still owns this loop.
    if database is not None:
        await database.close_database()


@asynccontextmanager
async def _clean_loop_environment(monkeypatch):
    """Isolate process-external clients and dispose loop-bound resources."""
    from agentflow_core.config import settings as config_settings

    # Ordinary tests exercise the deterministic local cache/lock fallback.
    # Tests of Redis itself opt in by restoring the configured URL. This
    # prevents sync TestClient portal loops from leaking real connections
    # and prevents stable test IDs from sharing locks/counters across runs.
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None)
    counter_redis = sys.modules.get("agentflow_core.llm.counter_redis")
    if counter_redis is not None:
        monkeypatch.setattr(counter_redis, "REDIS_URL", None)
    await _close_loop_bound_test_clients()
    _prepare_clean_test_environment()
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(_close_initialized_test_database)
        cleanup.callback(_finish_clean_test_environment)
        cleanup.push_async_callback(_close_loop_bound_test_clients)
        cleanup.push_async_callback(_stop_leftover_background_tasks)
        yield


@pytest_asyncio.fixture(loop_scope="function")
async def _function_environment(monkeypatch):
    async with _clean_loop_environment(monkeypatch):
        yield


@pytest_asyncio.fixture(loop_scope="module")
async def _module_environment(monkeypatch):
    async with _clean_loop_environment(monkeypatch):
        yield


@pytest.fixture
def _service_free_environment(monkeypatch):
    """Reset process-local state and keep ordinary tests off real Redis."""
    from agentflow_core.config import settings as config_settings

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None)
    counter_redis = sys.modules.get("agentflow_core.llm.counter_redis")
    if counter_redis is not None:
        monkeypatch.setattr(counter_redis, "REDIS_URL", None)
    _prepare_clean_test_environment()
    yield
    _finish_clean_test_environment()
    database = sys.modules.get("agentflow_core.database.connection")
    if database is not None:
        database._reset_tenant_registry_for_testing()


@pytest.fixture(autouse=True)
def clean_test_environment(request):
    """Pick the test's environment once the session has decided whether it owns a database.

    ``pytest_configure`` clears ``DATABASE_URL`` for a session that targets only the
    service-free tiers, so the choice is made per test, never at conftest import.
    """
    if not os.getenv("DATABASE_URL"):
        request.getfixturevalue("_service_free_environment")
        return
    marker = request.node.get_closest_marker("asyncio")
    use_module_loop = marker is not None and marker.kwargs.get("loop_scope") == "module"
    request.getfixturevalue("_module_environment" if use_module_loop else "_function_environment")
    request.getfixturevalue("cleanup_created_knowledge_bases")


async def _knowledge_base_record_exists(
    kb_id: str, tenant: str | None, session: "AsyncSession | None" = None
) -> bool | None:
    """Return whether ``kb_id`` already exists, or ``None`` when the DB is unavailable.

    A save that joins a caller's ``session`` is checked in that session, so the probe never nests a second one.
    """
    if not os.getenv("DATABASE_URL") or not tenant:
        return None

    import sqlalchemy as sa

    from agentflow_core.database.connection import get_current_tenant, get_database, set_current_tenant
    from agentflow_core.database.migration_models import KnowledgeBaseModel

    previous_tenant = get_current_tenant()
    set_current_tenant(tenant)
    try:
        kb_uuid = uuid.UUID(str(kb_id))
        query = sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == kb_uuid)
        if session is not None:
            return (await session.execute(query)).scalar_one_or_none() is not None
        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return (await owned_session.execute(query)).scalar_one_or_none() is not None
    except (RuntimeError, OSError, ValueError, ConnectionError, sa.exc.OperationalError, sa.exc.ProgrammingError):
        return None
    finally:
        set_current_tenant(previous_tenant)


@pytest.fixture(scope="function")
async def cleanup_created_knowledge_bases(monkeypatch):
    """Delete tenant KB rows created by a test, even when the test forgets teardown.

    Several integration tests instantiate ``KnowledgeBase`` directly and call
    ``initialize()``, which persists a row through ``save_to_database()``.
    Tracking inserts at that boundary catches those direct call sites without
    requiring every test to remember its own fixture-specific cleanup.
    Tracking requires the session database to distinguish inserted rows from updates.
    Tests without one have no persisted KB rows to clean up.
    """
    from agentflow_core.database.connection import get_current_tenant, set_current_tenant
    from agentflow_core.knowledge import kb_registry
    from agentflow_core.knowledge.knowledge_base import KnowledgeBase
    from agentflow_core.knowledge_bases.kb_lifecycle import delete_kb_resources

    created_kbs: dict[str, str | None] = {}
    original_save_to_database = KnowledgeBase.save_to_database

    async def tracking_save_to_database(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        tenant = getattr(self, "_tenant", None) or get_current_tenant()
        existed_before = await _knowledge_base_record_exists(str(self.id), tenant, kwargs.get("session"))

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


@pytest.fixture
def isolate_tool_registry():
    """Call it to drop, when the test ends, every code tool the global tool registry gains from that point on."""
    from agentflow_core.tools.registry import tool_registry

    snapshots = []

    def isolate() -> None:
        snapshots.append(tool_registry.snapshot())

    yield isolate
    if snapshots:
        tool_registry.restore(snapshots[0])


@pytest.fixture
def register_model_specs():
    """Register extension-owned model specs for one test, restoring the registry afterwards."""
    from agentflow_core.extensions import register_platform_model_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry

    snapshot = extension_contribution_registry.snapshot()
    registered = 0

    def register(specs):
        nonlocal registered
        registered += 1
        register_platform_model_policy(
            f"test-model-specs-{registered}",
            model_specs=specs,
            platform_model_replacements={},
        )

    yield register
    extension_contribution_registry.restore(snapshot)


@pytest.fixture(autouse=True)
def _restore_app_dependency_overrides():
    """Put the global app's ``dependency_overrides`` back after every test.

    Tests override the app's dependencies through ``api_client`` / ``act_as`` / ``app_dependency_overrides``,
    which restore on their own; this backstop stops an override a test forgot from authenticating every later
    test in the worker. An app first imported during the test starts from no overrides.
    """
    asgi = sys.modules.get("agentflow_core.app.asgi")
    snapshot = dict(asgi.app.dependency_overrides) if asgi is not None else {}
    yield
    asgi = sys.modules.get("agentflow_core.app.asgi")
    if asgi is not None and asgi.app.dependency_overrides != snapshot:
        asgi.app.dependency_overrides.clear()
        asgi.app.dependency_overrides.update(snapshot)


@pytest.fixture(scope="function", autouse=True)
def _clear_skill_defaults_cache():
    """Rescan skill content per test: tests patch content roots and scanners."""

    def clear_if_loaded():
        module = sys.modules.get("agentflow_core.skills.defaults")
        if module is not None:
            module.clear_skill_defaults_cache()

    clear_if_loaded()
    yield
    clear_if_loaded()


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

    from agentflow_core.artifacts.defaults import _DEFAULTS

    yield

    if _ARTIFACT_DEFAULTS_BASELINE is not None:
        _DEFAULTS.clear()
        _DEFAULTS.update(copy.deepcopy(_ARTIFACT_DEFAULTS_BASELINE))
        parsers = sys.modules.get("agentflow_core.streaming.artifact_parsers")
        if parsers is not None:
            parsers.invalidate_artifact_type_caches()


@pytest.fixture(scope="function")
def isolated_service_registry():
    """
    Provides a completely isolated service registry for each test.

    Use this when you need to ensure no services are registered initially.
    """
    from agentflow_core.utils.service_registry import ServiceRegistry

    return ServiceRegistry


@pytest.fixture(scope="function")
def full_test_environment():
    """
    Provides a complete test environment with all standard services.

    Use this for integration tests that need multiple services.
    """
    from tests.utils.unified_test_utils import TestServiceFactory

    return TestServiceFactory.setup_clean_test_environment()


@pytest.fixture(scope="function")
def test_assertions():
    """Provides access to standardized test assertions."""
    from tests.utils.unified_test_utils import TestAssertions

    return TestAssertions


_NESTED_LEASE_BASELINE_PATH = Path(__file__).resolve().parents[1] / "verification" / "nested_lease_baseline.txt"


@functools.cache
def _nested_lease_baseline() -> frozenset[str]:
    lines = _NESTED_LEASE_BASELINE_PATH.read_text(encoding="utf-8").splitlines()
    return frozenset(line for line in lines if line and not line.startswith("#"))


def _nested_lease_baselined(key: str) -> bool:
    """A test's own session (holder under tests/) or a listed holder; see verification/nested_lease_baseline.txt."""
    holder = key.partition(" <- held by ")[2]
    return holder.startswith("tests/") or f"* <- held by {holder}" in _nested_lease_baseline()


@pytest.fixture(autouse=True)
def _no_new_nested_leases():
    """Fail a test whose task opens a second session on a tenant it already holds, unless the holder is listed."""
    from agentflow_core.database.nested_leases import recorded_sites, site_key

    before = recorded_sites()
    yield
    after = recorded_sites()
    taken = {site_key(site) for site, count in after.items() if count > before.get(site, 0)}
    new = sorted(key for key in taken if not _nested_lease_baselined(key))
    if new:
        pytest.fail(
            "Nested tenant session (QRY-2): this task already held a session on the tenant. Pass the open session "
            "down, or wrap a reviewed exception in allow_nested_lease(reason).\n    " + "\n    ".join(new),
            pytrace=False,
        )


# Test roots that run with no PostgreSQL or Redis, locally and in CI's unit shards
# (``scripts/ci_test_sharding.py`` PARALLEL_TEST_ROOTS).
_SERVICE_FREE_TEST_ROOTS = frozenset({("tests", "unit"), ("tests", "component")})


def _targets_only_service_free_tiers(config: pytest.Config) -> bool:
    """True for the CI unit shard, or when every requested path lies under a service-free root."""
    if os.environ.get("CI_TEST_SHARD") == "unit":
        # scripts/run_ci_tests.sh passes ``tests/`` and the sharding plugin keeps only these roots.
        return True
    if not config.args:
        return False
    for arg in config.args:
        path = Path(arg.split("::", 1)[0])
        if not path.is_absolute():
            path = Path(config.invocation_params.dir) / path
        try:
            relative = path.resolve().relative_to(config.rootpath)
        except ValueError:
            return False
        if tuple(relative.parts[:2]) not in _SERVICE_FREE_TEST_ROOTS:
            return False
    return True


def _resume_garbage_collection() -> None:
    gc.set_threshold(*_GC_THRESHOLD)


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

    if _targets_only_service_free_tiers(config):
        # Unit and component tests never use PostgreSQL (CI runs them with no services at all).
        # A developer shell's DATABASE_URL must not make such a run provision a database.
        os.environ.pop("DATABASE_URL", None)

    # Before collection: test modules read DATABASE_URL/TENANT at import time. The
    # database itself is built during collection and joined in pytest_collection_finish.
    install_connection_guard()
    provision_session_database(config)
    if not hasattr(config, "workerinput") and getattr(config.option, "numprocesses", None):
        # The xdist controller neither collects nor runs tests, and its workers start only once this hook returns.
        _resume_garbage_collection()
        return

    from agentflow_core.database.nested_leases import set_nested_lease_policy
    from tests.fixtures.network_guard import NetworkGuard

    config.pluginmanager.register(NetworkGuard(), "network-guard")

    # QRY-2: record every nested lease; ``_no_new_nested_leases`` fails a test that takes one outside the baseline.
    # ``AGENTFLOW_TEST_NESTED_LEASES=raise`` raises at the site instead, which helps when tracing one down.
    set_nested_lease_policy(os.environ.get("AGENTFLOW_TEST_NESTED_LEASES", "record"))

    from agentflow_core.bundled.agents import register_agent_implementations

    # Import-owned prompt registrations must precede tests that replace their registry.
    register_agent_implementations()

    from agentflow_core.extensions.loader import load_configured_extensions
    from agentflow_core.tools.discovery import import_tool_modules

    # Extension tools and discovered tool modules otherwise register lazily, on the first
    # tenant bootstrap or tool-state load. When that first load runs inside a test that
    # swaps ``tool_registry``'s dicts for copies, those tools are dropped at teardown and
    # every later tenant bootstrap fails on unregistered tool defaults.
    load_configured_extensions()
    import_tool_modules()

    from agentflow_core.artifacts.defaults import _DEFAULTS, load_artifact_defaults

    load_artifact_defaults()
    _ARTIFACT_DEFAULTS_BASELINE = copy.deepcopy(_DEFAULTS)

    # Budget fixtures share one tenant name ("budget-disposable"), so their Redis
    # user counters share keys and one test's cleanup deletes another's. Postgres
    # state is per-test already; give each xdist worker its own Redis database.
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    redis_url = os.environ.get("BUDGET_TEST_REDIS_URL")
    if worker and redis_url:
        parsed = urlsplit(redis_url)
        database = int(parsed.path.lstrip("/") or 0) + int(worker.removeprefix("gw"))
        os.environ["BUDGET_TEST_REDIS_URL"] = urlunsplit(parsed._replace(path=f"/{database}"))


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_setupnodes(config, specs):
    """In the xdist controller, just before it starts the workers."""
    from tests.fixtures.compiled_tests import compile_selected_tests

    compile_selected_tests(config, len(specs))


def pytest_unconfigure(config):  # noqa: ARG001
    from tests.fixtures.session_database import drop_session_database

    drop_session_database()


def pytest_terminal_summary(terminalreporter, exitstatus, config):  # noqa: ARG001
    """List every call site that took a nested tenant session (QRY-2), and save them for CI."""
    from agentflow_core.database.nested_leases import recorded_sites

    sites = recorded_sites()
    if not sites:
        return
    terminalreporter.section("nested tenant sessions (QRY-2)")
    for site, count in sorted(sites.items()):
        terminalreporter.write_line(f"NESTED-LEASE {count:5d}  {site}")
    report_dir = os.environ.get("CI_REPORT_DIR")
    if report_dir:
        import json

        Path(report_dir).mkdir(parents=True, exist_ok=True)
        (Path(report_dir) / "nested_leases.json").write_text(json.dumps(sites, indent=2, sort_keys=True))


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Called after whole test run finished."""

    asyncio.run(_close_loop_bound_test_clients())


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
    original_tool = tool_function.get()

    # Create a deep copy with unique ID
    tool_copy = copy.deepcopy(original_tool)
    tool_copy._id = str(uuid.uuid4())

    # Make the name unique too to avoid conflicts
    tool_copy.name = f"{tool_copy.name}_{id(tool_copy)}"

    return tool_copy


# Test directories whose suites run against PostgreSQL as a whole. Their tests reach
# ``get_database()`` through endpoint code rather than a per-test prerequisite fixture.
_DATABASE_SUITE_DIRECTORIES = (("tests", "api"),)


# Custom test collection
def pytest_collection_modifyitems(config, items):  # noqa: ARG001
    """Modify test collection to add markers automatically.

    Stops the session when a database suite is collected without ``DATABASE_URL``.
    """
    if not os.getenv("DATABASE_URL"):
        database_suites = sorted(
            {
                "/".join(directory)
                for item in items
                for directory in _DATABASE_SUITE_DIRECTORIES
                if directory in zip(Path(str(item.fspath)).parts, Path(str(item.fspath)).parts[1:], strict=False)
            }
        )
        if database_suites:
            raise pytest.UsageError(
                f"DATABASE_URL is not set, and {', '.join(database_suites)} requires PostgreSQL. "
                "Set DATABASE_URL=postgresql+asyncpg://<user>:<password>@<host>:<port>/<database>; "
                "the test session creates its own database on that server."
            )
    for item in items:
        path_parts = Path(str(item.fspath)).parts

        # Auto-mark every test under a tests/integration/ directory.
        if ("tests", "integration") in zip(path_parts, path_parts[1:], strict=False):
            item.add_marker(pytest.mark.integration)


def pytest_collection_finish(session):
    """Exclude the collection-time heap from every later full GC.

    Collecting ``tests/`` imports the application and every test module, leaving
    ~1.6M tracked objects that outlive the session. Each generation-2 collection
    rescans all of them on the thread running the test's event loop; on 2-vCPU
    CI runners that froze the loop for 1-2.4s, long enough to expire armed
    asyncio timeouts (e.g. Redis' 2s connect timeout) in otherwise healthy tests.
    Collecting once and freezing the survivors keeps later full collections
    proportional to what tests allocate.

    The session database is built while collection runs; join it here, before the first test. The server that forks
    test children (``tests/fixtures/fast_child.py``) starts here too when a collected test uses it.
    """
    fast_child = sys.modules.get("tests.fixtures.fast_child")
    if fast_child is not None and not session.config.option.collectonly:
        modules = {module for item in session.items if (module := getattr(item, "module", None)) is not None}
        if any(hasattr(module, name) for module in modules for name in ("create_fast_child", "run_fast_child")):
            fast_child.start_server()

    from tests.fixtures.session_database import await_session_database

    await_session_database()

    from tests.fixtures.session_schema import start_session_schema_check

    start_session_schema_check(session.config)
    gc.collect()
    gc.freeze()
    _resume_garbage_collection()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    """Fail a test that leaves the shared session database with another schema, once its fixtures are torn down."""
    from tests.fixtures.session_schema import describe_schema_change

    try:
        result = yield
    except (Exception, pytest.fail.Exception) as error:
        if change := describe_schema_change(item.nodeid):
            error.add_note(change)
        raise
    if change := describe_schema_change(item.nodeid):
        pytest.fail(change, pytrace=False)
    return result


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
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.plugins.budget_context import budget_context_scope

    async def _admit_without_reservation(**_kwargs):
        return None

    # The chat service reaches both through their billing modules; the embedder imports them by name.
    for module in (
        "agentflow_core.llm.billing.dispatch_admission",
        "agentflow_core.knowledge.embedders.litellm_embedder",
    ):
        monkeypatch.setattr(f"{module}.arm_provider_dispatch_accounting", _admit_without_reservation)
    for module in ("agentflow_core.llm.billing.usage_recording", "agentflow_core.knowledge.embedders.litellm_embedder"):
        monkeypatch.setattr(f"{module}.require_provider_execution_accounting", lambda **_kwargs: None)

    with budget_context_scope(tenant_budget_context("test-tenant")):
        yield


@pytest.fixture
def stream_pricing_stub(monkeypatch):
    """Isolate money for stream token/trace tests; billing tests must use captured plans/receipts."""
    from unittest.mock import AsyncMock

    def price(**kwargs):
        return (
            {
                "input_cost_usd": 0,
                "output_cost_usd": 0,
                "cached_cost_usd": 0,
                "cache_write_cost_usd": 0,
                "total_cost_usd": 0,
                "pricing_version": "stream-protocol-fixture",
                "pricing_basis": {},
                "execution_charge": None,
            },
            kwargs["requested_model"],
            None,
        )

    monkeypatch.setattr("agentflow_core.llm.billing.provider_usage_pricing.priced_execution_breakdown", price)
    from agentflow_core.llm.billing import usage_recording

    monkeypatch.setattr(usage_recording, "record_llm_usage_event", AsyncMock(return_value=True))


@pytest.fixture
def litellm_chat_transport(monkeypatch):
    """Select the LiteLLM transport explicitly for generic orchestration tests.

    Native provider wire tests do not request this fixture and exercise the production selector.
    """
    from agentflow_core.llm.providers.litellm_transport import LiteLLMChatAdapter

    def select_transport(_model):
        return LiteLLMChatAdapter()

    monkeypatch.setattr("agentflow_core.llm.providers.selection.chat_adapter_for_model", select_transport)
