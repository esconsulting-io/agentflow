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
