"""Commands for installations that consume AgentFlow as a Python package."""

import argparse
from pathlib import Path

import uvicorn

import agentflow_core.config as config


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
