# Hello extension

A minimal, runnable AgentFlow extension: one agent (`HelloAgent`, a sub-agent of `MainAgent`), one tool
(`pick_greeting`), one prompt block (`hello_role`), one skill (`greeting-etiquette`), and one knowledge-base template
(`Hello Extension Docs`).

Load it by putting this directory on `PYTHONPATH` and naming the descriptor module:

```bash
export PYTHONPATH="$PWD/examples/hello_extension"
export AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
```

[`docs/extending.md`](../../docs/extending.md#walkthrough-the-hello-extension) walks through each file, how to run it,
and what a chat with `HelloAgent` returns. `tests/integration/test_hello_extension_example.py` converges it into a
fresh tenant database.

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
PYTHONPATH="$dest/site" .venv/bin/python - <<'PY'
from hello_extension.extension import extension
from framework.artifacts.defaults import load_artifact_defaults

print(extension.content_root)
card = next(d for d in load_artifact_defaults(extension.content_root / "artifacts") if d.name == "greeting_card")
assert card.mdx_source and card.example_data["language"] == "French"
PY
```
