import sys
import types

# Pre-stub heavy optional modules to avoid import errors in targeted core tests
import types as _types_mod


class _Doc:
    def __init__(self, pages=1):
        self.page_count = pages

    def load_page(self, _idx):
        class _Page:
            def get_pixmap(self, _matrix=None):
                class _PM:
                    def tobytes(self, _fmt="png"):
                        return b"img"

                return _PM()

            def get_text(self):
                return "sample text"

        return _Page()

    def close(self):
        pass


_fitz_mod = _types_mod.ModuleType("fitz")
_fitz_mod.open = lambda *_args, **_kwargs: _Doc(1)
_fitz_mod.Matrix = lambda *_args, **_kwargs: None
sys.modules["fitz"] = _fitz_mod  # PyMuPDF stub
# Only stub aiohttp when import fails
try:
    import aiohttp  # noqa: F401
except ImportError:
    import types as _types

    sys.modules["aiohttp"] = _types.ModuleType("aiohttp")
sys.modules.setdefault("sentence_transformers", types.SimpleNamespace(SentenceTransformer=object))
sys.modules.setdefault(
    "framework.knowledge.chunking",
    types.SimpleNamespace(
        ChunkingConfig=object,
        ChunkingStrategy=object,
    ),
)
sys.modules.setdefault("framework.knowledge.embedders.sentence_transformer", types.SimpleNamespace())
sys.modules.setdefault(
    "framework.knowledge.embedders",
    types.SimpleNamespace(
        SentenceTransformerEmbedder=object,
    ),
)
