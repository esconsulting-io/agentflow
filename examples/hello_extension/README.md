# hello extension

<!-- example addition: begin -->
This example is what `agentflow extension new` generates, plus the example additions listed below. From
`examples/` in a Core checkout, run the following command and rename `hello-extension` to `hello_extension`.

```sh
agentflow extension new hello --skill --artifact --kb --no-input --agent-id ed477293-5999-46eb-b650-d900103c595d
```

Core's `tests/component/test_extension_scaffold.py` runs the same command and fails on any other difference.
A line added to a generated file ends with an `example addition` comment. Longer additions sit between
`example addition: begin` and `example addition: end` comments. These files are not generated:

- `conftest.py` puts this directory on the import path, so Core's test suite runs these tests without installing the package.
- `hello_extension/api.py` adds an authenticated route at `GET /api/v1/hello/greetings`.
- `hello_extension/greetings.py` adds `pick_greeting`, which greets in English, French, Spanish or Japanese.
- `hello_extension/content/prompts/static/greeting_languages/PROMPT.md` tells HelloAgent when to use `pick_greeting`.
- `hello_extension/content/skills/greeting-etiquette/SKILL.md` adds a formal greeting playbook for other languages.
- `hello_extension/content/artifacts/greeting_card/ARTIFACT.py` adds a card that shows the greeting's language.
- `hello_extension/content/artifacts/greeting_card/VIEW.a2mdx` is that card's packaged view.
- `hello_extension/content/artifacts/greeting_card/EXAMPLE.json` is its French preview sample.
- `tests/test_example_additions.py` checks the additions.

From the Core checkout, `uv run --locked python -m pytest examples/hello_extension/tests` checks the extension
offline. The [Hello walkthrough](../../docs/extension-reference.md#walkthrough-the-hello-extension) explains each
file and shows how to chat with HelloAgent. The [integration test](../../tests/integration/test_hello_extension_example.py)
checks the catalog in a fresh tenant database. Open **Configuration → Artifacts → Language greeting card** to
preview the French sample.

<!-- example addition: end -->
Use Python 3.11 and uv. From this directory, run

```sh
uv sync
uv run pytest
```

The tests run Core's offline extension check. No database or model key is needed.
The package pins agentflow-backend 0.25.0 with the brand extra for Core's built-in extension.
The editable source in `[tool.uv.sources]` points to your local Core checkout.
Update that relative path if you move either repository. Remove the source table if your index serves Core.

## Try a greeting

Copy the settings in `.env.local.example` into Core's `.env.local` with this directory's absolute
path, unless you used `--link`. Keep any existing modules (comma-separated) and paths (colon-separated on Linux).
Add a model key in Core, run `make up` there and ask “Please greet Sam by name.”
Edit the display label in `hello_extension/agents.py`. Keep the UUID stable across deployments.
If you change the internal agent name, update the matching targets under `content/` too.

## CI and Docker

Set the GitHub Actions variable `CORE_REF` to a Core commit with the pinned version and the
secret `CORE_READ_TOKEN` to a token with read access to that repository. CI builds the matching
wheel and ignores local uv sources.

Use the Core Dockerfile's `production` target built from that same commit. The default
`agentflow:0.25.0` is a local tag. Build it from a Core checkout where you have
access to the pinned SugarBun source.

```sh
make sugarbun-source
docker build --target production --build-context sugarbun-source=.sugarbun-source -t agentflow:0.25.0 .
```

Then run the following commands from this extension directory. If your team already built
the matching production image, substitute its tag or digest for the local tag.

```sh
docker build --build-arg AGENTFLOW_IMAGE=agentflow:0.25.0 -t hello-extension .
docker run --rm hello-extension python -m agentflow_core.bootstrap.check_extensions
```

Core provides the runtime in `/app`, the Python environment in `/opt/venv` and the startup
command. The build pins every installed package to its existing version before installing the
extension. Add runtime dependencies to `project.dependencies` in `pyproject.toml`. If a dependency
requires a different version of a Core package, the image build fails.
