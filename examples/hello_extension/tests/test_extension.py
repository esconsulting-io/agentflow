import pytest

from agentflow_core.extensions.api.testing import check_extension


@pytest.fixture(scope="module")
def result():
    return check_extension("hello_extension.extension")


def test_extension(result):
    assert not result.warnings, result.summary
    assert "HelloAgent" in result.names("agent")
    assert "hello_greet" in result.names("tool")
    assert "hello_role" in result.names("prompt")


def test_formal_greeting(result):
    assert "hello-greeting" in result.names("skill")


def test_greeting_card(result):
    assert result.artifact_view("hello_card").example_data == {"message": "Hello, Sam!"}


def test_website_template(result):
    assert "hello_docs" in result.names("KB template")
