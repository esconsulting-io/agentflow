"""Malformed worker replies are controlled calculation failures, never partial saves."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.spreadsheets import engine


@pytest.mark.parametrize("stdout", [b"", b"null", b"\xff"])
async def test_invalid_worker_output_is_a_calculation_error(monkeypatch, stdout):
    worker = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(stdout, b"")))
    monkeypatch.setattr(engine.asyncio, "create_subprocess_exec", AsyncMock(return_value=worker))
    workbook = {"title": "Demo", "sheets": [{"name": "Input", "cells": {"A1": {"value": 1}}}]}
    with pytest.raises(engine.SpreadsheetCalculationError, match="Calculation returned invalid results"):
        await engine.prepare_spreadsheet(workbook)
