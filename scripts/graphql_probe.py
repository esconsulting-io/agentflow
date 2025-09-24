from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from dotenv import load_dotenv


async def run_list_tasks(
    query_json: str | None, limit: int | None, offset: int | None
) -> dict[str, Any]:
    # Ensure project root is on sys.path so top-level packages like `tools` resolve
    this_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(this_dir)
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    # Import inside function to ensure decorators/registrations run
    from tools.tasks.tasks_tools import list_tasks

    query = json.loads(query_json) if query_json else None
    return await list_tasks(query=query, limit=limit, offset=offset)


async def run_create_task(
    name: str,
    order: int,
    source: str,
    description: str | None,
    due_at: str | None,
    status: str | None,
) -> dict[str, Any]:
    this_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(this_dir)
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    from tools.tasks.tasks_tools import create_task

    return await create_task(
        name=name,
        order=order,
        source=source,
        description=description,
        dueAt=due_at,
        status=status,
    )


async def run_raw(
    operation_name: str,
    query: str,
    variables_json: str | None,
    profile: str | None,
    headers_json: str | None,
) -> dict[str, Any]:
    this_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(this_dir)
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    from tools.graphql.client_singleton import get_graphql_client

    client = await get_graphql_client()
    if client is None:
        raise RuntimeError("GraphQL client not available")
    variables = json.loads(variables_json) if variables_json else None
    extra_headers = json.loads(headers_json) if headers_json else None
    return await client.execute(
        operation_name, query, variables, profile=profile, extra_headers=extra_headers
    )


async def main() -> int:
    load_dotenv(override=True)

    parser = argparse.ArgumentParser(
        description="GraphQL probe runner (bypass agent UI)"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_show = subparsers.add_parser(
        "show-config", help="Show resolved GraphQL config (non-secret)"
    )

    p_list = subparsers.add_parser("list-tasks", help="Run list_tasks tool")
    p_list.add_argument(
        "--query",
        default=None,
        help='Query payload as JSON (e.g., "{\\"assignees\\":[\\"...\\"],\\"completed\\":false}")',
    )
    p_list.add_argument("--limit", type=int, default=None)
    p_list.add_argument("--offset", type=int, default=None)

    p_create = subparsers.add_parser("create-task", help="Run create_task tool")
    p_create.add_argument("--name", required=True)
    p_create.add_argument("--order", type=int, default=0)
    p_create.add_argument("--source", default="syncly")
    p_create.add_argument("--description", default=None)
    p_create.add_argument("--due-at", dest="due_at", default=None)
    p_create.add_argument("--status", default=None)

    p_raw = subparsers.add_parser(
        "raw", help="Execute a raw GraphQL document via GraphQLClient"
    )
    p_raw.add_argument("--operation", required=True, help="Operation name")
    p_raw.add_argument("--query", help="GraphQL document string")
    p_raw.add_argument(
        "--query-file", help="Path to a .graphql file containing the document"
    )
    p_raw.add_argument("--variables", default=None, help="Variables as JSON string")
    p_raw.add_argument(
        "--profile", default=None, help="Client profile to use (default if omitted)"
    )
    p_raw.add_argument(
        "--headers",
        default=None,
        help='Extra headers as JSON (e.g., "{\\"x-api-key\\":\\"...\\"}")',
    )

    args = parser.parse_args()

    try:
        if args.command == "show-config":
            # Print resolved, non-sensitive config
            url = os.getenv("GRAPHQL_DEFAULT_URL") or os.getenv("TASKS_GRAPHQL_URL")
            token_present = bool(
                os.getenv("GRAPHQL_DEFAULT_BEARER_TOKEN") or os.getenv("BEARER_TOKEN")
            )
            auth_scheme = (os.getenv("GRAPHQL_AUTH_SCHEME") or "Bearer").strip()
            api_key_present = bool(os.getenv("GRAPHQL_API_KEY"))
            extra_headers_env = os.getenv("GRAPHQL_EXTRA_HEADERS")
            extra_header_keys: list[str] | None = None
            if extra_headers_env:
                try:
                    extra_header_keys = list(json.loads(extra_headers_env).keys())
                except Exception:
                    extra_header_keys = ["<malformed JSON>"]

            print(
                json.dumps(
                    {
                        "base_url": url,
                        "auth_scheme": auth_scheme,
                        "bearer_token_present": token_present,
                        "api_key_present": api_key_present,
                        "extra_header_keys": extra_header_keys,
                    },
                    indent=2,
                )
            )
            return 0
        elif args.command == "list-tasks":
            data = await run_list_tasks(
                query_json=args.query, limit=args.limit, offset=args.offset
            )
        elif args.command == "create-task":
            data = await run_create_task(
                name=args.name,
                order=args.order,
                source=args.source,
                description=args.description,
                due_at=args.due_at,
                status=args.status,
            )
        elif args.command == "raw":
            doc = None
            if args.query_file:
                with open(args.query_file, encoding="utf-8") as f:
                    doc = f.read()
            elif args.query:
                doc = args.query
            else:
                raise ValueError("Provide --query or --query-file")
            data = await run_raw(
                operation_name=args.operation,
                query=doc,
                variables_json=args.variables,
                profile=args.profile,
                headers_json=args.headers,
            )
        else:
            raise ValueError(f"Unknown command: {args.command}")

        print(json.dumps({"ok": True, "data": data}, indent=2))
        return 0
    except Exception as e:
        # Avoid leaking tokens; show minimal structured error
        print(json.dumps({"ok": False, "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
