"""
Simple test to verify async test fixes work without framework imports.
"""
import asyncio
import pytest


@pytest.mark.asyncio
async def test_simple_async():
    """Simple async test to verify pytest-asyncio is working."""
    await asyncio.sleep(0.1)
    assert True


@pytest.mark.asyncio
async def test_another_async():
    """Another async test."""
    result = await asyncio.gather(asyncio.sleep(0.05), asyncio.sleep(0.05))
    assert result is not None
