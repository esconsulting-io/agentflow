"""The fixed tokenizer loads from the pinned offline cache, never the network (TEST-4 hermetic tier)."""

import hashlib
import os
from pathlib import Path

import pytest
import tiktoken

from agentflow_core.utils.token_count import FIXED_TOKENIZER_ENCODING, fixed_tokenizer

# tiktoken names a cached file by the sha1 of its blob URL and checks the content against this sha256.
_CL100K_CACHE_NAME = hashlib.sha1(
    b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
).hexdigest()
_CL100K_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


def test_cl100k_cache_file_is_pinned_and_intact():
    cached = Path(os.environ["TIKTOKEN_CACHE_DIR"]) / _CL100K_CACHE_NAME
    assert hashlib.sha256(cached.read_bytes()).hexdigest() == _CL100K_SHA256


def test_fixed_tokenizer_loads_without_network(monkeypatch: pytest.MonkeyPatch):
    # Drop tiktoken's registry and the framework memo so the encoding is read from the cache directory again.
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    fixed_tokenizer.cache_clear()
    assert FIXED_TOKENIZER_ENCODING == "cl100k_base"
    assert fixed_tokenizer().encode("hello world") == [15339, 1917]
