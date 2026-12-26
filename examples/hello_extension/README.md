# Hello extension

A minimal, runnable AgentFlow extension: one agent (`HelloAgent`, a sub-agent of `MainAgent`), one tool
(`pick_greeting`), one prompt block (`hello_role`), one skill (`greeting-etiquette`), and one knowledge-base template
(`Hello Extension Docs`).

Load it by putting this directory on `PYTHONPATH` and naming the descriptor module:

```bash
export PYTHONPATH="$PWD/examples/hello_extension"
export AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
```

The [Hello walkthrough](../../docs/extension-reference.md#walkthrough-the-hello-extension) explains each file and shows how
to chat with `HelloAgent`. Run `uv run --locked python -m pytest examples/hello_extension/tests` from the Core
checkout to check the extension offline. The [integration test](../../tests/integration/test_hello_extension_example.py)
checks the catalog in a fresh tenant database.

The [greeting card](hello_extension/content/artifacts/greeting_card) gives HelloAgent a designed artifact.
Open **Configuration → Artifacts → Greeting card** to preview the French sample. A chat can use the same
layout with different values, for example `{"language":"Spanish","message":"¡Hola, Ana!"}`.

## Check the installed wheel

From the Core checkout, after `uv sync --locked`, build and install into a fresh directory. Point discovery
at the installed package only, replacing any example source path.

```bash
dest=$(mktemp -d)
uv build --wheel examples/hello_extension --out-dir "$dest/dist"
uv pip install --target "$dest/site" "$dest"/dist/*.whl
PYTHONPATH="$dest/site" AGENTFLOW_EXTENSION_MODULES=hello_extension.extension \
  .venv/bin/python -m agentflow_core.bootstrap.check_extensions
```

Look for `1 artifact` in the summary. Core validates the packaged view and its example together
when it discovers the artifact. Check the French preview in the web app as described above.
