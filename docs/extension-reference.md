# Unreleased extension reference additions

The extension reference is published under [`guides/extensions/`](guides/extensions/descriptor.mdx). This file holds
only the parts that describe behaviour no release ships yet: `agentflow extension new` (with `--agent-id`) and
`ExtensionCheckResult.names`. Published `.mdx` pages go live on merge, so this material moves into them once a release
ships these features. Do not duplicate published reference content here.

## The Hello example is the scaffold plus marked additions

[`examples/hello_extension/`](../examples/hello_extension/) is exactly what
`agentflow extension new hello --skill --artifact --kb --no-input --agent-id ed477293-5999-46eb-b650-d900103c595d`
generates, plus a few example additions. Its `pyproject.toml`, `README.md`, `Dockerfile`, `.github/` workflow and
`tests/test_extension.py` are generated; `conftest.py` and `tests/test_example_additions.py` are additions.

A line added to a generated file ends with an `# example addition` comment. Longer additions sit between
`example addition: begin` and `example addition: end` comments, and the example's README lists every added file.
`tests/component/test_extension_scaffold.py` generates a fresh scaffold with the same command and fails on any other
difference, so the example always shows what `agentflow extension new` produces today. The `[tool.uv.build-backend]`
table quoted in [Artifact types](guides/extensions/artifacts.mdx#include-content-files-in-your-package) is the one
the command generates.

## The generated test and `result.names`

The generated Hello test checks each declaration by name:

```python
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
```

`result.names("tool")` gives the sorted names this extension added of one kind. The kinds are the ones the summary
counts, such as `"agent"`, `"prompt"`, `"skill"`, `"artifact"` and `"KB template"`. A kind with nothing added gives an
empty tuple. This belongs with the other result methods in [Test an extension](guides/extensions/testing.mdx).
