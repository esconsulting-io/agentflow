"""Minimal sycamore stub for tests.

Provides an `init` attribute so tests that patch `sycamore.init` can resolve
the module import without requiring the real dependency.
"""

def init(*args, **kwargs):  # type: ignore[unused-argument]
    return None


