import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.medium, pytest.mark.mock_only]


def test_flashrank_reranker_fallback(monkeypatch):
    # Import target after monkeypatch binding symbol path
    from framework.knowledge.rerankers import sentence_transformer as st_mod

    created = {}

    class FakeRanker:
        def __init__(
            self, model_name: str, max_length: int = 512, cache_dir: str = None
        ):
            # Simulate 404 for unsupported sentence-transformers id
            if model_name.startswith("sentence-transformers/"):
                raise RuntimeError(
                    "404 Client Error: Not Found for url: flashrank/.../sentence-transformers.zip"
                )
            created["model_name"] = model_name

    monkeypatch.setattr(st_mod, "Ranker", FakeRanker, raising=True)

    # Use invalid model id that previously caused 404
    reranker = st_mod.SentenceTransformerReranker(
        model_name="sentence-transformers/all-MiniLM-L6-v2"
    )

    # Ensure fallback model was used
    assert created.get("model_name") == "ms-marco-TinyBERT-L-2-v2"
