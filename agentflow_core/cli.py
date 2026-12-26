"""Commands for installations that consume AgentFlow as a Python package."""

import argparse
from pathlib import Path
import subprocess

import uvicorn

import agentflow_core.config as config
from agentflow_core.extensions import scaffold


def serve() -> None:
    """Run the installed ASGI application with its bundled logging config."""
    parser = argparse.ArgumentParser(description="Serve the installed AgentFlow runtime")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    uvicorn.run(
        "agentflow_core.main:app",
        host=args.host,
        port=args.port,
        workers=args.workers,
        log_config=str(Path(config.__file__).parent / "uvicorn_logging.json"),
    )


def main() -> None:
    """Run the authoring CLI."""
    parser = argparse.ArgumentParser(prog="agentflow")
    extension = parser.add_subparsers(required=True).add_parser("extension", help="Manage extensions")
    new = extension.add_subparsers(required=True).add_parser("new", help="Create a local extension package")
    scaffold.configure(new)
    args = parser.parse_args()
    try:
        scaffold.create(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        new.error(str(exc))
