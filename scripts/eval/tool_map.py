"""Dump the current tool-agent mapping for meta-loop proposals.

Introspects all active @tool() decorators and outputs a structured
JSON report of which tools are assigned to which agents, with
descriptions. Used by the meta-loop to give the autonomous agent
context about tool-level levers.

Usage:
    uv run python -m scripts.eval.tool_map
    uv run python -m scripts.eval.tool_map --format json --output tool_map.json
    uv run python -m scripts.eval.tool_map --agent MeetingsAgent
"""

import argparse
import ast
from collections import defaultdict
import json
import os
import sys


def _extract_tools_from_file(filepath: str) -> list[dict]:
    """Parse a Python file's AST to extract @tool() decorator metadata."""
    with open(filepath, encoding="utf-8") as f:
        source = f.read()

    try:
        tree = ast.parse(source, filename=filepath)
    except SyntaxError:
        return []

    tools = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        for decorator in node.decorator_list:
            # Match @tool(...) calls
            if not isinstance(decorator, ast.Call):
                continue

            func = decorator.func
            is_tool = (isinstance(func, ast.Name) and func.id == "tool") or (
                isinstance(func, ast.Attribute) and func.attr == "tool"
            )
            if not is_tool:
                continue

            # Extract keyword arguments
            kwargs = {}
            for kw in decorator.keywords:
                if kw.arg and isinstance(kw.value, ast.Constant):
                    kwargs[kw.arg] = kw.value.value
                elif kw.arg and isinstance(kw.value, ast.List):
                    kwargs[kw.arg] = [elt.value for elt in kw.value.elts if isinstance(elt, ast.Constant)]

            tool_name = kwargs.get("name", node.name)
            description = kwargs.get("description", "")
            label = kwargs.get("label", "")

            # agent= can be a string or list
            agent = kwargs.get("agent", kwargs.get("target_agents"))
            if isinstance(agent, str):
                agents = [agent]
            elif isinstance(agent, list):
                agents = agent
            else:
                agents = []

            # Extract first line of docstring as fallback description
            if not description and node.body:
                first_stmt = node.body[0]
                if isinstance(first_stmt, ast.Expr) and isinstance(first_stmt.value, ast.Constant):
                    doc = first_stmt.value.value
                    if isinstance(doc, str):
                        description = doc.strip().split("\n")[0][:200]

            tools.append(
                {
                    "name": tool_name,
                    "agents": agents,
                    "description": description[:200] if description else "",
                    "label": label,
                    "file": filepath,
                    "function": node.name,
                    "line": node.lineno,
                }
            )

    return tools


def scan_tools(tools_dir: str) -> list[dict]:
    """Scan all .py files under tools/ for @tool() decorators."""
    all_tools = []
    for root, _dirs, files in os.walk(tools_dir):
        for fname in sorted(files):
            if not fname.endswith(".py") or fname.startswith("_"):
                continue
            filepath = os.path.join(root, fname)
            all_tools.extend(_extract_tools_from_file(filepath))
    return all_tools


def build_agent_map(tools: list[dict]) -> dict:
    """Group tools by agent, including an 'unassigned' group."""
    agent_map: dict[str, list[dict]] = defaultdict(list)
    for tool in tools:
        if tool["agents"]:
            for agent in tool["agents"]:
                agent_map[agent].append(tool)
        else:
            agent_map["(unassigned)"].append(tool)
    return dict(sorted(agent_map.items()))


def print_table(agent_map: dict, filter_agent: str | None = None) -> None:
    """Print a human-readable table of tool-agent assignments."""
    for agent, tools in agent_map.items():
        if filter_agent and agent != filter_agent:
            continue
        print(f"\n## {agent} ({len(tools)} tools)\n")
        print(f"{'Tool':<30} {'Description':<70} {'File'}")
        print(f"{'-' * 30} {'-' * 70} {'-' * 40}")
        for t in sorted(tools, key=lambda x: x["name"]):
            desc = t["description"][:67] + "..." if len(t["description"]) > 70 else t["description"]
            relpath = os.path.relpath(t["file"])
            print(f"{t['name']:<30} {desc:<70} {relpath}:{t['line']}")


def main():
    parser = argparse.ArgumentParser(description="Dump tool-agent mapping for meta-loop proposals")
    parser.add_argument("--format", choices=["table", "json"], default="table", help="Output format")
    parser.add_argument("--output", default=None, help="Write output to file (default: stdout)")
    parser.add_argument("--agent", default=None, help="Filter to a specific agent")
    args = parser.parse_args()

    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    tools_dir = os.path.join(project_root, "tools")

    if not os.path.isdir(tools_dir):
        print(f"ERROR: tools directory not found at {tools_dir}", file=sys.stderr)
        sys.exit(1)

    tools = scan_tools(tools_dir)
    agent_map = build_agent_map(tools)

    if args.format == "json":
        output = json.dumps({"tools": tools, "agent_map": agent_map}, indent=2)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(output)
            print(f"Written to {args.output}")
        else:
            print(output)
    else:
        if args.output:
            import io

            buf = io.StringIO()
            _orig_print = print
            # Redirect print to buffer — simpler than refactoring print_table
            import builtins

            builtins.print = lambda *a, **kw: _orig_print(*a, **kw, file=buf)
            print_table(agent_map, args.agent)
            builtins.print = _orig_print
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(buf.getvalue())
            _orig_print(f"Written to {args.output}")
        else:
            print_table(agent_map, args.agent)

    total = len(tools)
    agents_count = len([a for a in agent_map if a != "(unassigned)"])
    print(f"\nTotal: {total} tools across {agents_count} agents")


if __name__ == "__main__":
    main()
