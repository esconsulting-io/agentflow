"""Malformed or over-size worker replies are controlled calculation failures, never partial saves."""

import asyncio
import signal
import sys

import pytest

from agentflow_core.spreadsheets import engine

_WORKBOOK = {"title": "Demo", "sheets": [{"name": "Input", "cells": {"A1": {"value": 1}}}]}


def _replace_worker(monkeypatch, script: str) -> list[asyncio.subprocess.Process]:
    spawn = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def worker(*_args, **kwargs):
        child = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(engine.asyncio, "create_subprocess_exec", worker)
    return children


@pytest.mark.parametrize("stdout", [b"", b"null", b"\xff"])
async def test_invalid_worker_output_is_a_calculation_error(monkeypatch, stdout):
    _replace_worker(monkeypatch, f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({stdout!r})")
    with pytest.raises(engine.SpreadsheetCalculationError, match="Calculation returned invalid results"):
        await engine.prepare_spreadsheet(_WORKBOOK)


async def test_worker_output_over_its_cap_kills_the_worker_and_fails_the_calculation(monkeypatch):
    monkeypatch.setattr(engine, "MAX_WORKER_STDOUT_BYTES", 4096)
    children = _replace_worker(
        monkeypatch,
        "import sys\nsys.stdin.buffer.read()\nwhile True:\n    sys.stdout.buffer.write(b' ' * 4096)\n",
    )
    with pytest.raises(engine.SpreadsheetCalculationError, match="Calculation output exceeded its size limit"):
        await engine.prepare_spreadsheet(_WORKBOOK)
    assert [child.returncode for child in children] == [-signal.SIGKILL]
