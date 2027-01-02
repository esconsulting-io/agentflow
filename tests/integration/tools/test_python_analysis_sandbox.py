"""execute_code / python_stats run real Python on Pyodide inside the SugarBun sandbox worker pool.

Every test drives the registered tool functions through the real ``SandboxWorkerPool`` and a real SugarBun worker
loading the vendored Pyodide assets, in a real tenant database where execute_code saves each run as a
``code_execution_result`` artifact. Cached datasets are served by replacing only the dataset read
(``resolve_dataset``) with in-memory ``ResolvedDataset`` values; ``tests/integration/test_data_bound_views.py``
covers a dataset cached by a real agent turn.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import shutil
import uuid

import pytest

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import get_artifact_default, load_artifact_defaults
from agentflow_core.bootstrap.resource_catalog import sync_resource_defaults
from agentflow_core.bundled.tools.data import execute_code as execute_code_module
from agentflow_core.bundled.tools.data.execute_code import execute_code, python_stats
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.dataset_store import ResolvedDataset
from agentflow_core.datasets import Dataset, DatasetColumn
from agentflow_core.exceptions import ToolError
from agentflow_core.tools.runtime_context import (
    ToolConversationContext,
    ToolExecutionContext,
    ToolPrincipalContext,
    ToolRuntimeContext,
)
from agentflow_core.tools.sandbox.pyodide_assets import (
    PyodideAssetError,
    require_pyodide_dir,
    resolve_pyodide_dir,
)
from agentflow_core.tools.sandbox.worker_pool import get_sandbox_worker_pool, shutdown_sandbox_worker_pool
from tests.fixtures.prerequisites import (
    pyodide_assets,  # noqa: F401 - pytest fixture
    sugarbun_runtime,  # noqa: F401 - pytest fixture
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.process_settings import configure_process_settings

REPO_ROOT = Path(__file__).resolve().parents[3]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("sugarbun_runtime"),
    pytest.mark.usefixtures("pyodide_assets"),
]


@dataclass(frozen=True)
class SandboxTenant:
    id: str
    conversation_id: str


@pytest.fixture
async def sandbox_tenant(processing_tenant):
    """A fresh tenant, so a fresh sandbox worker, with a conversation that owns its Python results."""
    user_id = canonical_test_user_id("auth0|pyodide-analyst")
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=user_id)
    try:
        load_artifact_defaults()
        result_type = get_artifact_default("code_execution_result")
        assert result_type is not None
        await sync_resource_defaults(await get_database(), [], [result_type], {})
        conversation = await ConversationService.create_conversation(owner_user_id=user_id, title="Python analysis")
        yield SandboxTenant(id=processing_tenant, conversation_id=conversation.id)
    finally:
        clear_context()
        await shutdown_sandbox_worker_pool()


@pytest.fixture
def cache(monkeypatch, sandbox_tenant):
    """Datasets this conversation has cached, keyed by cache id."""
    datasets: dict[str, ResolvedDataset] = {}

    async def resolve(conversation_id: str, cache_id: str) -> ResolvedDataset | None:
        assert conversation_id == sandbox_tenant.conversation_id
        return datasets.get(cache_id)

    monkeypatch.setattr(execute_code_module, "resolve_dataset", resolve)
    return datasets


def _cached(datasets, cache_id: str, rows: list[dict], families: dict[str, str]) -> str:
    datasets[cache_id] = ResolvedDataset(
        cache_id=cache_id,
        tool_name="get_sales_orders",
        tool_call_id="call_source",
        created_at=datetime.now(UTC),
        dataset=Dataset(
            rows=rows,
            columns=[DatasetColumn(name=name, type_family=family) for name, family in families.items()],
        ),
        truncated=False,
        partial_periods=None,
        note=None,
        forecast_levels=None,
    )
    return cache_id


def _runtime(sandbox_tenant: SandboxTenant, *, worker_tenant_id: str | None = None) -> ToolRuntimeContext:
    """A call in the tenant's conversation; ``worker_tenant_id`` names a different sandbox worker owner."""
    return ToolRuntimeContext(
        memory_enabled=True,
        memory_policy=None,
        execution=ToolExecutionContext(call_id=f"call_{uuid.uuid4().hex[:8]}"),
        conversation=ToolConversationContext(
            conversation_id=sandbox_tenant.conversation_id, message_id=f"msg_{uuid.uuid4().hex[:8]}"
        ),
        identity=ToolPrincipalContext(tenant_id=worker_tenant_id or sandbox_tenant.id, user_id="pyodide-analyst"),
    )


def _ready_spare():
    pool = get_sandbox_worker_pool()
    with pool._active_condition:
        assert pool._active_condition.wait_for(lambda: pool._spare is not None, timeout=10)
        worker = pool._spare
    assert worker is not None
    worker.ensure_ready(timeout=60)
    return worker


async def test_pandas_numpy_analysis_over_a_cached_dataset_returns_correct_results(sandbox_tenant, cache):
    dataset = _cached(
        cache,
        "cr_00000000a001",
        [
            {"region": "north", "amount": 10.5, "sold_on": "2026-01-03"},
            {"region": "south", "amount": 4.0, "sold_on": "2026-02-10"},
            {"region": "north", "amount": 2.5, "sold_on": "2026-03-15"},
            {"region": "south", "amount": 7.0, "sold_on": "2026-01-20"},
        ],
        {"region": "string", "amount": "numeric", "sold_on": "temporal"},
    )

    response = await execute_code(
        language="python",
        code=(
            "import numpy as np\n"
            "import pandas as pd\n"
            "by_region = df.groupby('region')['amount'].sum()\n"
            "print(len(df))\n"
            "result = {\n"
            "    'by_region': by_region,\n"
            "    'std': float(np.std(df['amount'].to_numpy())),\n"
            "    'latest': df['sold_on'].max(),\n"
            "    'months': sorted(pd.to_datetime(df['sold_on']).dt.month.unique()),\n"
            "}\n"
        ),
        dataset=dataset,
        runtime=_runtime(sandbox_tenant),
    )

    assert response["status"] == "success"
    assert (response["dataset"], response["dataset_rows"], response["dataset_truncated"]) == (dataset, 4, False)
    assert response["stdout"] == "4\n"
    assert response["result"] == {
        "by_region": {"north": 13.0, "south": 11.0},
        "std": pytest.approx(math.sqrt(9.375)),
        "latest": "2026-03-15",
        "months": [1, 2, 3],
    }
    [artifact_id] = response["artifact_ids"]
    artifact = await ArtifactService.get_artifact(artifact_id)
    assert artifact is not None
    assert (artifact.artifact_type, artifact.conversation_id) == (
        "code_execution_result",
        sandbox_tenant.conversation_id,
    )
    assert artifact.content["status"] == "success"
    assert artifact.content["code"].startswith("import numpy as np\n")
    assert (artifact.content["result"], artifact.content["error"]) == (response["result"], None)
    assert (artifact.content["stdout"], artifact.content["stdout_truncated"]) == ("4\n", False)
    assert artifact.content["dataset"] == {"cache_id": dataset, "rows": 4, "truncated": False}
    assert artifact.content["execution_time"] == response["execution_time"]


async def test_code_that_raises_is_saved_as_a_failed_python_result(sandbox_tenant):
    with pytest.raises(ToolError, match="ZeroDivisionError") as exc_info:
        await execute_code(language="python", code="print('before')\nresult = 1 / 0", runtime=_runtime(sandbox_tenant))

    assert exc_info.value.error_type == "CodeExecutionError"
    assert exc_info.value.details["stdout"] == "before\n"
    [artifact_id] = exc_info.value.details["artifact_ids"]
    artifact = await ArtifactService.get_artifact(artifact_id)
    assert artifact is not None
    assert artifact.content["status"] == "error"
    assert artifact.content["result"] is None
    assert artifact.content["error"].endswith("ZeroDivisionError: division by zero")
    assert artifact.content["stdout"] == "before\n"
    assert artifact.content["dataset"] is None


async def test_python_stats_describes_the_dataset_and_rejects_unknown_columns(sandbox_tenant, cache):
    dataset = _cached(
        cache,
        "cr_00000000a002",
        [{"x": x, "y": x * 2, "label": "k"} for x in range(1, 5)],
        {"x": "numeric", "y": "numeric", "label": "string"},
    )

    stats = await python_stats(dataset=dataset, runtime=_runtime(sandbox_tenant))

    assert stats["result"]["shape"] == {"rows": 4, "columns": 2}
    assert stats["result"]["descriptive_stats"]["x"]["mean"] == 2.5
    assert stats["result"]["descriptive_stats"]["y"]["max"] == 8.0
    assert stats["result"]["correlations"]["x"]["y"] == pytest.approx(1.0)
    assert stats["result"]["data_info"]["missing_values"] == {"x": 0, "y": 0}
    assert "artifact_ids" not in stats

    with pytest.raises(ToolError, match=r"Unknown columns \['missing'\]"):
        await python_stats(dataset=dataset, columns=["x", "missing"], runtime=_runtime(sandbox_tenant))


# One run attempts every host capability, so a single worker start proves them all. Each attempt records its own
# outcome: a grant that leaks shows up as that attempt's result instead of its denial.
_ESCAPE_ATTEMPTS = """
import os
import subprocess

import js


async def read_through_sugarbun():
    return await js.sugarbun.readText({host_file!r})


async def read_through_python():
    return open({host_file!r}).read()


async def write_through_python():
    return open({written_file!r}, "w").write("escaped")


async def fetch():
    return str(await js.fetch("https://example.com/"))


async def host_call():
    return str(await js.sugarbun.hostCall("integration.credential", js.JSON.parse("{{}}")))


async def run_process():
    return str(subprocess.run(["/bin/echo", "escaped"]))


async def sugarbun_environment():
    return str(js.sugarbun.env.get("PYODIDE_SANDBOX_TEST_SECRET"))


result = {{"environ": dict(os.environ)}}
for attempt in (
    read_through_sugarbun,
    read_through_python,
    write_through_python,
    fetch,
    host_call,
    run_process,
    sugarbun_environment,
):
    try:
        result[attempt.__name__] = {{"returned": await attempt()}}
    except Exception as exc:
        result[attempt.__name__] = {{"raised": f"{{type(exc).__name__}}: {{exc}}"}}
"""


async def test_sandbox_denies_every_host_capability(sandbox_tenant, tmp_path, monkeypatch):
    monkeypatch.setenv("PYODIDE_SANDBOX_TEST_SECRET", "env secret")
    host_file = tmp_path.resolve() / "host-secret.txt"
    host_file.write_text("host secret")
    written_file = tmp_path.resolve() / "written.txt"

    response = await execute_code(
        language="python",
        code=_ESCAPE_ATTEMPTS.format(host_file=str(host_file), written_file=str(written_file)),
        runtime=_runtime(sandbox_tenant),
    )

    outcomes = response["result"]
    denials = {
        "read_through_sugarbun": f'PermissionDenied: read access to "{host_file}" denied',
        "read_through_python": "FileNotFoundError",
        "write_through_python": "FileNotFoundError",
        "fetch": "The Python sandbox has no network access: https://example.com/",
        "host_call": "Host calls are not available to sandboxed code",
        "run_process": "OSError",
    }
    environ = outcomes.pop("environ")
    assert outcomes.pop("sugarbun_environment") == {"returned": "jsnull"}
    assert outcomes.keys() == denials.keys()
    for attempt, denial in denials.items():
        assert denial in outcomes[attempt].get("raised", ""), (attempt, outcomes[attempt])
    assert not written_file.exists()
    assert "PYODIDE_SANDBOX_TEST_SECRET" not in environ
    assert "env secret" not in str(environ)


async def test_memory_exhaustion_and_a_hung_script_end_only_their_own_worker(sandbox_tenant, monkeypatch):
    with pytest.raises(ToolError, match="MemoryError"):
        await execute_code(
            language="python", code="block = bytearray(1536 * 1024 * 1024)", runtime=_runtime(sandbox_tenant)
        )

    hung_worker = await asyncio.to_thread(_ready_spare)
    assert hung_worker is not None and hung_worker.is_running()
    monkeypatch.setattr(execute_code_module, "EXECUTION_TIMEOUT_SECONDS", 2.0)
    with pytest.raises(ToolError, match="timed out after 2.0 seconds") as exc_info:
        await execute_code(language="python", code="while True:\n    pass", runtime=_runtime(sandbox_tenant))

    assert exc_info.value.error_type == "CodeExecutionTimeout"
    assert not hung_worker.is_running()
    response = await execute_code(language="python", code="result = 6 * 7", runtime=_runtime(sandbox_tenant))
    assert response["result"] == 42


async def test_pristine_reserve_is_consumed_once_across_tenants(sandbox_tenant):
    pool = get_sandbox_worker_pool()
    pool.prewarm()
    first = await asyncio.to_thread(_ready_spare)
    patch_pandas = "import pandas\npandas.DataFrame.sum = lambda self, *a, **k: 'patched'\nresult = 1"
    sum_column = "import pandas\nresult = pandas.DataFrame({'a': [1, 2]}).sum()"
    response = await execute_code(language="python", code=patch_pandas, runtime=_runtime(sandbox_tenant))
    assert response["result"] == 1
    assert not first.is_running()

    for tenant in (f"{sandbox_tenant.id}-other", sandbox_tenant.id):
        worker = await asyncio.to_thread(_ready_spare)
        response = await execute_code(
            language="python", code=sum_column, runtime=_runtime(sandbox_tenant, worker_tenant_id=tenant)
        )
        assert response["result"] == {"a": 3}
        assert not worker.is_running()


# Python compiles a module again, without an error, when it cannot use the bytecode beside the source. This reloads the
# code of every module the runtime has loaded, with compiling refused.
_LOAD_WITHOUT_COMPILING = """
import importlib._bootstrap_external as external
import importlib.util
import sys
import zipimport


def refuse(*args, **kwargs):
    raise RuntimeError("compiled from source")


external.SourceLoader.source_to_code = refuse
zipimport._compile_source = refuse
loaded, compiled = [], []
for spec in [getattr(module, "__spec__", None) for module in list(sys.modules.values())]:
    if isinstance(getattr(spec, "loader", None), (external.SourceFileLoader, zipimport.zipimporter)):
        try:
            spec.loader.get_code(spec.name)
            loaded.append(spec.name)
        except RuntimeError:
            compiled.append(spec.name)
result = {"magic_number": importlib.util.MAGIC_NUMBER.hex(), "loaded": loaded, "compiled": compiled}
"""


async def test_the_runtime_loads_its_modules_from_the_shipped_bytecode(sandbox_tenant):
    response = await execute_code(language="python", code=_LOAD_WITHOUT_COMPILING, runtime=_runtime(sandbox_tenant))

    manifest = json.loads((REPO_ROOT / "agentflow_core/sandbox/pyodide/assets.json").read_text(encoding="utf-8"))
    assert response["result"]["magic_number"] == manifest["bytecode"]["magic_number"]
    assert response["result"]["compiled"] == []
    assert {"json", "numpy", "pandas", "dateutil", "six"} <= set(response["result"]["loaded"])


async def test_datasets_over_the_row_limit_are_rejected(sandbox_tenant, cache):
    rows = [{"i": index} for index in range(execute_code_module.MAX_TABLE_ROWS + 1)]
    dataset = _cached(cache, "cr_00000000a003", rows, {"i": "numeric"})

    with pytest.raises(ToolError, match="has 500,001 rows") as exc_info:
        await execute_code(
            language="python", code="result = len(df)", dataset=dataset, runtime=_runtime(sandbox_tenant)
        )

    assert exc_info.value.error_type == "CodeExecutionInputTooLarge"


async def test_datasets_over_the_csv_byte_limit_are_rejected(sandbox_tenant, cache):
    rows = [{"i": index, "padding": "x" * 200} for index in range(100_000)]
    dataset = _cached(cache, "cr_00000000a004", rows, {"i": "numeric", "padding": "string"})

    with pytest.raises(ToolError, match="bytes as CSV; execute_code accepts at most 16,777,216") as exc_info:
        await execute_code(
            language="python", code="result = len(df)", dataset=dataset, runtime=_runtime(sandbox_tenant)
        )

    assert exc_info.value.error_type == "CodeExecutionInputTooLarge"


async def test_unknown_cache_ids_are_rejected(sandbox_tenant, cache):
    with pytest.raises(ToolError, match="cr_00000000dead is not a cached dataset") as exc_info:
        await execute_code(
            language="python", code="result = len(df)", dataset="cr_00000000dead", runtime=_runtime(sandbox_tenant)
        )

    assert exc_info.value.error_type == "CodeExecutionDatasetNotFound"


async def test_altered_pyodide_assets_are_refused(sandbox_tenant, tmp_path, monkeypatch):
    altered = tmp_path / "pyodide"
    shutil.copytree(resolve_pyodide_dir(), altered)
    Path(altered, "extra.js").write_text("globalThis.injected = true;")

    configure_process_settings(monkeypatch, AGENTFLOW_PYODIDE_DIR=str(altered))
    with pytest.raises(PyodideAssetError, match=r"unexpected \['extra.js'\]"):
        require_pyodide_dir()

    os.remove(altered / "extra.js")
    with Path(altered, "pyodide.mjs").open("a") as handle:
        handle.write("\n")

    with pytest.raises(PyodideAssetError, match="'pyodide.mjs' failed its integrity check"):
        await execute_code(language="python", code="result = 1", runtime=_runtime(sandbox_tenant))


async def test_javascript_dataset_and_artifact(sandbox_tenant, cache):
    dataset = _cached(cache, "cr_00000000a004", [{"amount": 4}, {"amount": 7}], {"amount": "numeric"})
    response = await execute_code(
        language="javascript",
        code="console.log(rows.length); result = rows.reduce((s,r)=>s+r.amount,0)",
        dataset=dataset,
        runtime=_runtime(sandbox_tenant),
    )
    assert response["result"] == 11
    artifact = await ArtifactService.get_artifact(response["artifact_ids"][0])
    assert artifact.content["language"] == "javascript"
    assert artifact.content["stdout"] == "2\n"
    assert artifact.content["result"] == 11

    revised = await execute_code(
        language="javascript",
        code_result_id=artifact.id,
        old_text="s+r.amount",
        code="s+r.amount*2",
        runtime=_runtime(sandbox_tenant),
    )
    assert revised["result"] == 22
    assert revised["artifact_ids"] != [artifact.id]
    assert (await ArtifactService.get_artifact(artifact.id)).content["result"] == 11


async def test_javascript_revises_failed_source_and_preserves_shape_order(sandbox_tenant):
    runtime = _runtime(sandbox_tenant)
    source = """
    const boxes = [{x:0.7,width:0.2,y:0.3},{x:0,width:0.2,y:0.1},{x:0.1,width:0.1,y:0.2}];
    slideLayout.align(boxes, 'top');
    result = slideLayout.distribute(boxes, 'horizontal');
    """
    with pytest.raises(ToolError, match="failed") as failed:
        await execute_code(language="javascript", code=source, runtime=runtime)
    prior = failed.value.details["artifact_ids"][0]
    other = SandboxTenant(sandbox_tenant.id, f"conv_{uuid.uuid4().hex[:12]}")
    with pytest.raises(ToolError, match="in this conversation"):
        await execute_code(
            language="javascript", code_result_id=prior, old_text="width:", code="height:", runtime=_runtime(other)
        )
    with pytest.raises(ToolError, match="exceeds 200000"):
        await execute_code(
            language="javascript",
            code_result_id=prior,
            old_text="width:",
            code="x" * 70000,
            replace_all=True,
            runtime=runtime,
        )
    with pytest.raises(ToolError, match="found 3 times"):
        await execute_code(
            language="javascript", code_result_id=prior, old_text="width:", code="height:", runtime=runtime
        )
    revised = await execute_code(
        language="javascript",
        code_result_id=prior,
        old_text="width:",
        code="height:0.2,width:",
        replace_all=True,
        runtime=runtime,
    )
    assert [box["x"] for box in revised["result"]] == pytest.approx([0.7, 0, 0.4])
    assert [box["y"] for box in revised["result"]] == [0.1, 0.1, 0.1]


async def test_javascript_errors_and_isolation(sandbox_tenant):
    runtime = _runtime(sandbox_tenant)
    with pytest.raises(ToolError, match="failed") as caught:
        await execute_code(
            language="javascript", code="globalThis.leak=1; console.log('before'); throw Error('stop')", runtime=runtime
        )
    artifact = await ArtifactService.get_artifact(caught.value.details["artifact_ids"][0])
    assert "stop" in artifact.content["error"]
    assert artifact.content["stdout"] == "before\n"
    response = await execute_code(
        language="javascript", code="result = [typeof leak,typeof process,typeof require]", runtime=runtime
    )
    assert response["result"] == ["undefined"] * 3


async def test_javascript_timeout_then_fresh_run_and_bounded_console(sandbox_tenant, monkeypatch):
    runtime = _runtime(sandbox_tenant)
    monkeypatch.setattr(execute_code_module, "EXECUTION_TIMEOUT_SECONDS", 2.0)
    with pytest.raises(ToolError) as caught:
        await execute_code(language="javascript", code="while (true) {}", runtime=runtime)
    assert caught.value.error_type == "CodeExecutionTimeout"
    recovered = await execute_code(
        language="javascript", code="console.log('x'.repeat(100001)); result = 0", runtime=runtime
    )
    assert recovered["result"] == 0
    assert recovered["stdout_truncated"] and len(recovered["stdout"]) == recovered["stdout_char_limit"] == 100000


@pytest.mark.parametrize("code", ["result = ;", "result = 1n", "result = Infinity"])
async def test_javascript_invalid_program_or_result_is_a_failed_artifact(sandbox_tenant, code):
    with pytest.raises(ToolError) as caught:
        await execute_code(language="javascript", code=code, runtime=_runtime(sandbox_tenant))
    artifact = await ArtifactService.get_artifact(caught.value.details["artifact_ids"][0])
    assert artifact.content["status"] == "error"
    assert artifact.content["error"]
    assert artifact.content["code"] == code


@pytest.mark.parametrize("extension,language", [("ts", "typescript"), ("js", "javascript")])
async def test_sugarbun_publishes_only_explicitly_shared_output(sandbox_tenant, extension, language):
    from agentflow_core.models.executable import ExecutionContext
    from agentflow_core.models.tool_data import ToolData
    from agentflow_core.tools.tool_service import tool_runtime_from_data

    spec = get_artifact_default("runtime_result")
    assert spec is not None
    await sync_resource_defaults(await get_database(), [], [spec], {})
    data = ToolData(
        is_public=True,
        id="regional-orders",
        name="regional_orders",
        description="Order totals by region.",
        function_code="export function regional_orders() { "
        'return [{region:"North",orders:13},{region:"South",orders:11}]; }',
        metadata={"module_s3_key": f"orders/module.{extension}"},
        configuration={
            "secure_execution": True,
            "sandbox_mode": "sugarbun",
            "execution_timeout": 30,
            "export_name": "regional_orders",
            "param_names": [],
        },
        source="toolkit",
    )
    tool = tool_runtime_from_data(data)
    runtime = _runtime(sandbox_tenant)
    rows = [{"region": "North", "orders": 13}, {"region": "South", "orders": 11}]
    assert await tool._execute_live({}, ExecutionContext(call_id="private"), runtime, call_timeout=30) == rows
    data.configuration["result_artifact"] = "runtime_result"
    tool = tool_runtime_from_data(data)
    published = await tool._execute_live({}, ExecutionContext(call_id="shared"), runtime, call_timeout=30)
    [key] = published["artifact_ids"]
    saved = await ArtifactService.get_artifact(key)
    assert saved is not None and saved.conversation_id == sandbox_tenant.conversation_id
    assert saved.artifact_type == "runtime_result" and published["result"] == rows
    assert saved.content["execution_time"] >= 0
    assert saved.content == {
        "result": rows,
        "language": language,
        "status": "success",
        "execution_time": saved.content["execution_time"],
    }
