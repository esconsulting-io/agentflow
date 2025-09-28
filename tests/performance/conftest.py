# Performance Test Configuration
"""
Configuration for performance tests.

Performance tests focus on testing system performance, load capacity,
and benchmarks.
"""

import pytest


@pytest.fixture(scope="session")
def performance_test_config():
    """Configuration for performance tests."""
    return {
        "test_timeout": 300,
        "benchmark_iterations": 100,
        "performance_threshold_ms": 5000,
        "log_level": "ERROR",
    }
