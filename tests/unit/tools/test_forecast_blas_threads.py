"""Tests run linear algebra on one thread (``tests/conftest.py``); the product does not. Both give one forecast."""

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import numpy as np

from tools.data.forecast import _forecast

START = datetime(2025, 1, 1)
PROGRAM = """
import json
from tests.unit.tools.test_forecast_blas_threads import seeded_hourly_forecast
print(json.dumps(seeded_hourly_forecast()))
"""


def seeded_hourly_forecast() -> dict:
    """Three days of hourly revenue with a daily season; the seed fixes the simulated interval bounds."""
    rows = [
        {
            "period": (START + timedelta(hours=hour)).isoformat(timespec="minutes"),
            "revenue": 500 + hour * 0.7 + 120 * math.sin(hour * math.pi / 12) + (hour * 37) % 23,
        }
        for hour in range(24 * 3)
    ]
    # statsmodels seeds each simulation from the operating system, so no two unseeded forecasts share their bounds.
    seeded = np.random.default_rng
    with patch.object(np.random, "default_rng", lambda *_: seeded(0)):
        return _forecast(rows, "period", "revenue", 24, [80, 95], None)


def test_a_forecast_is_the_same_on_the_tests_one_thread_and_on_the_products_default_threads():
    """Fails if the single thread the tests use hides a forecast that the product's thread count changes."""
    product = {
        name: value for name, value in os.environ.items() if name not in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    }
    # OpenBLAS reads its thread count once, when numpy loads it, so the product's setting needs its own process.
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM],
        cwd=Path(__file__).resolve().parents[3],
        env=product,
        capture_output=True,
        text=True,
        check=True,
    )
    on_default_threads = json.loads(result.stdout.splitlines()[-1])

    assert on_default_threads == seeded_hourly_forecast()
    assert "Holt-Winters" in on_default_threads["note"]
    assert on_default_threads["rows"][-1]["lo95"] < on_default_threads["rows"][-1]["forecast"]
