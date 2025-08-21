import sys
import types

# Pre-stub heavy optional modules to avoid import errors in targeted core tests
sys.modules.setdefault('fitz', types.SimpleNamespace())  # PyMuPDF
sys.modules.setdefault('aiohttp', types.SimpleNamespace())
sys.modules.setdefault('sentence_transformers', types.SimpleNamespace(SentenceTransformer=object))
sys.modules.setdefault('framework.knowledge.chunking', types.SimpleNamespace(
    ChunkingConfig=object,
    ChunkingStrategy=object,
))
sys.modules.setdefault('framework.knowledge.embedders.sentence_transformer', types.SimpleNamespace())
sys.modules.setdefault('framework.knowledge.embedders', types.SimpleNamespace(
    SentenceTransformerEmbedder=object,
    OpenAIEmbedder=object,
))

