"""Example addition: check what this example adds to the generated scaffold."""

import pytest

from agentflow_core.extensions.api.testing import check_extension


@pytest.fixture(scope="module")
def result():
    return check_extension("hello_extension.extension")


def test_language_greeting(result):
    assert "pick_greeting" in result.names("tool")
    assert "greeting_languages" in result.names("prompt")
    assert "greeting-etiquette" in result.names("skill")


def test_language_greeting_card(result):
    card = result.artifact_view("greeting_card")
    assert card.example_data == {"language": "French", "message": "Bonjour, Camille !"}
