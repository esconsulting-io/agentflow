from pathlib import Path

from agentflow_core.extensions.api.testing import check_extension


def test_hello_extension(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    result = check_extension("hello_extension.extension")
    assert result.warnings == ()
    card = result.artifact_view("greeting_card")
    assert card.example_data == {"language": "French", "message": "Bonjour, Camille !"}
