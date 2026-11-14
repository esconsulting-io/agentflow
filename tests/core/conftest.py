import sys
import types

# Only stub aiohttp when import fails
try:
    import aiohttp  # noqa: F401
except ImportError:
    import types as _types

    sys.modules["aiohttp"] = _types.ModuleType("aiohttp")
sys.modules.setdefault(
    "framework.knowledge.chunking",
    types.SimpleNamespace(
        ChunkingConfig=object,
        ChunkingStrategy=object,
    ),
)
