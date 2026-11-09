#!/usr/bin/env python3
"""Compare warm integration validation against a pinned baseline on disposable local PostgreSQL.

Uses real ToolService catalog SQL/session lifecycle and real integration filtering.
Synthetic tool decoding and integration-provider availability are fixed substitutes.
Excludes authority reads, network/provider latency, chat preparation and rendering.
This is a component benchmark, never an estimate of end-to-end production savings.
Requires CHAT_BENCH_DATABASE_URL naming the disposable chat_latency_benchmark DB.
"""

import argparse
import ast
import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import event, make_url, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.agents import agent_factory, database_registry
from framework.agents.agent_factory import AgentFactory
from framework.integrations import availability
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from framework.services.tool_service import ToolService
from framework.tools.integration_dependencies import ToolIntegrationDependency


def baseline_validator(ref: str):
    factory_source = subprocess.check_output(["git", "show", f"{ref}:framework/agents/agent_factory.py"], text=True)
    factory_node = next(
        node
        for node in ast.walk(ast.parse(factory_source))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_resolve_assignment_tools"
    )
    factory_node.decorator_list = []
    factory_namespace = dict(vars(agent_factory))
    exec(compile(ast.Module(body=[factory_node], type_ignores=[]), "baseline-factory", "exec"), factory_namespace)
    resolve = factory_namespace[factory_node.name]
    source = subprocess.check_output(["git", "show", f"{ref}:framework/agents/database_registry.py"], text=True)
    node = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_cached_agent_integration_availability_is_current"
    )
    namespace = dict(vars(database_registry))
    namespace["AgentFactory"] = SimpleNamespace(
        _resolve_assignment_tools=resolve, _filter_available_sub_agents=AgentFactory._filter_available_sub_agents
    )
    namespace["AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED"] = True
    exec(compile(ast.Module(body=[node], type_ignores=[]), "baseline-validator", "exec"), namespace)
    return namespace[node.name], resolve


async def benchmark(args):
    url = make_url(os.environ["CHAT_BENCH_DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1"} or url.database != "chat_latency_benchmark":
        raise ValueError("Only disposable local chat_latency_benchmark is allowed")
    engine = create_async_engine(url, pool_size=5, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine)
    reads = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def count_reads(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal reads
        if statement.startswith("SELECT * FROM tools"):
            reads += 1

    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS tools (name text PRIMARY KEY, available boolean, archived_at timestamp)"
                )
            )
            await connection.execute(
                text("INSERT INTO tools VALUES (:name, true, NULL) ON CONFLICT DO NOTHING"),
                [{"name": f"benchmark_tool_{index}"} for index in range(max(args.tools))],
            )
            await connection.execute(
                text(
                    "INSERT INTO tools VALUES (:name, :available, NULL) "
                    "ON CONFLICT (name) DO UPDATE SET available=EXCLUDED.available"
                ),
                [{"name": "inactive_fixture", "available": False}, {"name": "quoted'fixture", "available": True}],
            )
        before, resolve_before = baseline_validator(args.baseline_ref)
        integration_read = AsyncMock(return_value=SimpleNamespace(available=True))

        def decode(row):
            return SimpleNamespace(
                name=row.name,
                integration_dependencies=(
                    ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
                ),
            )

        results = []
        with (
            patch(
                "framework.services.tool_service.get_database",
                AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory)),
            ),
            patch.object(ToolService, "_row_to_tool_data", decode),
            patch("framework.services.tool_service.tool_runtime_from_data", lambda tool: tool),
            patch("framework.agents.agent_factory.tool_registry.get_tool", lambda _name: None),
            patch.object(availability, "get_integration_dependency_availability", integration_read),
            patch.object(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
            patch.object(database_registry, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
        ):
            selection = [
                "benchmark_tool_0",
                "quoted'fixture",
                "inactive_fixture",
                "missing_fixture",
                "benchmark_tool_0",
            ]
            selected = await ToolService.list_tools_by_names(selection)
            assert [tool.name for tool in selected] == ["benchmark_tool_0", "quoted'fixture", "benchmark_tool_0"]
            reads = 0
            assert await ToolService.list_tools_by_names([]) == []
            assert reads == 0
            for count in args.tools:
                names = [f"benchmark_tool_{index}" for index in range(count)]
                agent = SimpleNamespace(name="Benchmark", _active_available_sub_agent_ids=frozenset())
                await AgentFactory._resolve_assignment_tools(agent, names)
                # Keep both metadata formats for independently extracted baseline helpers.
                agent._integration_dependent_tool_names = frozenset(names)
                assignment = ActiveAgentToolAssignments(
                    agent_id="benchmark",
                    agent_name="Benchmark",
                    tool_fingerprints=tuple((n, n) for n in names),
                    agent_updated_at="benchmark",
                )
                samples = {"baseline": [], "candidate": []}
                for run in range(args.runs + 1):
                    variants = [
                        ("baseline", before),
                        ("candidate", database_registry._cached_agent_integration_availability_is_current),
                    ]
                    if run % 2:
                        variants.reverse()
                    for variant, validate in variants:
                        reads = 0
                        integration_read.reset_mock()
                        started = time.perf_counter()
                        assert await validate(agent, assignment, ())
                        elapsed = (time.perf_counter() - started) * 1000
                        assert reads == (count if variant == "baseline" else 0)
                        assert integration_read.await_count == 1
                        if run:
                            samples[variant].append(elapsed)
                results.append(
                    {
                        "tools": count,
                        "catalog_reads_per_validation": {"baseline": count, "candidate": 0},
                        "integration_checks_per_validation": 1,
                        "samples_ms": samples,
                        "median_ms": {key: statistics.median(value) for key, value in samples.items()},
                    }
                )
                cold_samples = {"baseline": [], "candidate": []}
                for run in range(args.runs + 1):
                    variants = [("baseline", resolve_before), ("candidate", AgentFactory._resolve_assignment_tools)]
                    if run % 2:
                        variants.reverse()
                    for variant, resolve in variants:
                        reads = 0
                        integration_read.reset_mock()
                        cold_agent = SimpleNamespace(name="ColdBenchmark")
                        started = time.perf_counter()
                        resolved = await resolve(cold_agent, names)
                        elapsed = (time.perf_counter() - started) * 1000
                        assert [tool.name for tool in resolved] == names
                        assert reads == (count if variant == "baseline" else 1)
                        assert integration_read.await_count == 1
                        if run:
                            cold_samples[variant].append(elapsed)
                results[-1]["cold_catalog_resolution"] = {
                    "catalog_reads": {"baseline": count, "candidate": 1},
                    "samples_ms": cold_samples,
                    "median_ms": {key: statistics.median(value) for key, value in cold_samples.items()},
                }
        print(
            json.dumps(
                {
                    "kind": "local_component_benchmark_not_end_to_end",
                    "baseline_ref": args.baseline_ref,
                    "runs": args.runs,
                    "exclusions": (
                        "authority queries, tool decoding, integration network, provider, preparation, browser"
                    ),
                    "results": results,
                },
                indent=2,
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", default="da55bcca6964754c75e4b4e795a6bc076cb70620")
    parser.add_argument("--tools", type=int, nargs="+", default=[1, 70, 200])
    parser.add_argument("--runs", type=int, default=20)
    arguments = parser.parse_args()
    if not 1 <= arguments.runs <= 100 or not all(1 <= count <= 1000 for count in arguments.tools):
        parser.error("runs must be 1..100 and tool counts 1..1000")
    asyncio.run(benchmark(arguments))
