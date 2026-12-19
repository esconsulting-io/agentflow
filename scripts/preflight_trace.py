"""Opt-in spans. Never persist command lines, log output or environment values."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import time

current_check = ContextVar("check", default=None)


@contextmanager
def span(phase, name="", **fields):
    if os.getenv("PREFLIGHT_PROFILE") != "1":
        yield {}
        return
    token = current_check.set(name) if phase == "check" else None
    start = time.monotonic()
    try:
        # The caller may add fields that it only knows at the end.
        yield fields
    finally:
        row = dict(phase=phase, name=name, check=current_check.get(), start=start, end=time.monotonic(), **fields)
        if token is not None:
            current_check.reset(token)
        with Path(".preflight/spans.jsonl").open("a") as stream:
            print(json.dumps(row), file=stream)
