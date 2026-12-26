# Extending AgentFlow

Use the default extension API version (2). Pass knowledge base IDs through the runtime scope and use the assigned `retrieval` tool for searches.

An extension is a Python package that adds features to an AgentFlow installation. You'll build a welcome
desk that can greet visitors and show a greeting card. Then you'll check the agent, tool, card, settings
and location hierarchy without starting a server. You don't need a database, model key or web app.

## Prepare an empty directory

Use Bash on Linux or macOS, [uv](https://docs.astral.sh/uv/getting-started/installation/) and the
AgentFlow Core wheel from the same build as this guide. Ask your installation owner for the file named
`agentflow_backend-…whl`. Use a build that includes `AgentFlowAPI` and the extension test kit.

Put that one wheel in an otherwise empty directory. Open a terminal there. Run each block in order
in the **same shell**, including the lines that start with `cat` and the closing markers.

```bash
uv venv --python 3.11
source .venv/bin/activate
wheel=(./agentflow_backend-*.whl)
uv pip install "${wheel[0]}[brand]"
```

Expect a new `.venv` and an installation summary that includes `agentflow-backend`. uv can download
Python 3.11 if needed. The `brand` extra supplies dependencies for a built-in extension.
If uv can't find the wheel, check the filename and your working directory.
If a dependency download fails, check your package index and network access.

## Write the extension and its first test

Core loads a module by name, reads its `extension` object and calls `setup(af)` once. Type `af.` in
your editor to explore the [registration groups](extension-reference.md#registration-groups).

This block creates the package, writes its entry point and adds a test beside it. It produces no
output on success. Use a writable directory and keep filenames and capitalization exactly as shown.

```bash
mkdir -p welcome/content/artifacts/welcome_card
touch welcome/__init__.py
cat > welcome/extension.py <<'PY'
from pathlib import Path

from agentflow_core.extensions import AgentFlowAPI, AgentFlowExtension, ScopeLevel, SettingsField, SettingsSection


class Places:
    scope_levels = (
        ScopeLevel("area", "Area", can_enter=False),
        ScopeLevel("site", "Site", parent="area", can_enter=True),
    )

    async def list_scope_options(self, *, principal, parent=None):
        return []


def setup(af: AgentFlowAPI) -> None:
    from welcome.greeter import Greeter

    af.agents.add("Greeter", Greeter, tools=["welcome_visitor"])
    af.scopes.directory("places", Places())
    af.settings.section(SettingsSection(
        "welcome", "Welcome", (SettingsField("word", "Greeting", "text", default="Hello"),)
    ))


extension = AgentFlowExtension(
    id="welcome", version="0.1.0", setup=setup,
    content_root=Path(__file__).resolve().parent / "content",
)
PY

cat > check_welcome.py <<'PY'
from agentflow_core.extensions.api.testing import check_extension

result = check_extension("welcome.extension", providers={"scope_directory": "places"})
print(result.summary)
assert not result.warnings, result.warnings
assert [(x.id, x.parent, x.can_enter) for x in result.scope_levels("places")] == [
    ("area", None, False), ("site", "area", True)
]
assert result.settings_section("welcome").fields[0].default == "Hello"
assert result.artifact_view("welcome_card").example_data["message"] == "Hello, Sam!"
print("Welcome checks passed")
PY
```

The directory declares that a site belongs to an area. It returns no options, so nobody gains access.
The setting declares a default that administrators can change. The test inspects the declaration,
without reading a tenant's saved values. Finish the files below before running it.

## Give the agent a tool

The agent is a worker that the main agent can call. Importing this module inside setup also declares
the tool. Use the UUID below for this walkthrough. When you create your own agent, generate a new
UUID once and keep it stable across installations.

```bash
cat > welcome/greeter.py <<'PY'
from agentflow_core.extensions.api.agents import MAIN_AGENT_NAME, SubAgent, sub_agent
from agentflow_core.extensions.api.tools import tool


@tool(name="welcome_visitor", label="Welcome visitor", description="Greet a visitor by name.", icon="chat")
async def welcome_visitor(name: str) -> dict[str, str]:
    """Greet a visitor by name."""
    return {"message": f"Hello, {name}!"}


@sub_agent(
    agent_id="538cb36a-6900-4dad-ba55-b08af4293d6c",
    name="Greeter", label="Greeter", parents=[MAIN_AGENT_NAME], icon="chat",
    description="Welcome visitors by name and show their greeting on a welcome card.",
)
class Greeter(SubAgent):
    """Welcome a visitor."""
PY
```

Expect a silent return to the prompt. If the shell keeps waiting, put the final `PY` alone at
the start of a line. The tool uses a fixed greeting so you can run it without tenant settings.

## Give the greeting a view

An artifact is structured output that chat can display. Here the Python file defines the output,
the view displays its message and the JSON supplies a sample for validation and preview.

```bash
cat > welcome/content/artifacts/welcome_card/ARTIFACT.py <<'PY'
from agentflow_core.extensions.api.artifacts import artifact


@artifact(name="welcome_card", label="Welcome card", description="Show a greeting.", agent="Greeter")
def summarize(content):
    """Display a greeting as `<welcome_card>{"message":"Hello, Sam!"}</welcome_card>`."""
    return {"title": content["message"]}
PY

cat > welcome/content/artifacts/welcome_card/VIEW.a2mdx <<'VIEW'
@surface welcome-card catalog=basic
@root
<Card id="card" title="Welcome">
  <Text id="message">{{/message}}</Text>
</Card>
VIEW

cat > welcome/content/artifacts/welcome_card/EXAMPLE.json <<'JSON'
{"message":"Hello, Sam!"}
JSON
```

These writes are silent too. If Bash reports a missing directory, check that you're still in the
directory containing `welcome` and that the first block created the `welcome_card` folder.

## Run the checks

```bash
python -m agentflow_core.extensions.check_imports .
python check_welcome.py
```

Look for **use only the public extension API**, then a summary with one agent, one tool, one artifact,
one provider and two scope levels, followed by **Welcome checks passed**. If an import is rejected,
use the [public import table](extension-reference.md#supported-python-imports). If a name is missing,
compare the names in setup, the decorators and the artifact folder. A view error identifies the file
and line to fix. The kit runs your code in a fresh process. It is not a sandbox.

## Select the provider for startup

The test selected `places` only in its child process. For Core to use it, set the provider separately
from the extension module. These exports apply to this shell.

```bash
export AGENTFLOW_EXTENSION_MODULES=welcome.extension
export AGENTFLOW_SCOPE_DIRECTORY_PROVIDER=places
python -m agentflow_core.bootstrap.check_extensions
```

Expect the same welcome summary without an inactive-provider warning. Other built-in extensions may
also appear. If you see a warning, set the variable it names to the exact registered ID and repeat
the check. A module path ends in `extension`, without `.py`. For a running installation, install your
package in the server's Python environment and set the variables there too.

## Where to go next

The [extension reference](extension-reference.md) covers the public API, packaging, access policies,
content and deployment. For a working directory with user-specific access, try the
[Northwind example](../examples/northwind_extension/README.md).

### Walkthrough: the hello extension

[Run Hello](extension-reference.md#walkthrough-the-hello-extension), the output of `agentflow extension new` with a
prompt, skills, a knowledge base and an artifact, plus an authenticated route and a second tool.

### Adding an agent

[Choose an agent ID, parent agents and default tools](extension-reference.md#adding-an-agent).

### Ship an artifact view

[Package a view with sample data](extension-reference.md#ship-an-artifact-view) for validation and preview.

### Machine authentication

[Verify service tokens yourself](admin-auth-providers.md#machine-authentication-providers) with a provider registered as
`af.auth.machine_provider` and selected by `AGENTFLOW_MACHINE_AUTH_PROVIDER`. If users and machines share an issuer, the
provider must define `supports`, or a machine can be accepted as a user.

### Scope access policy

[Check access to conversations and personal data](extension-reference.md#scope-access-policy) on the server.

### Scope directory levels

[Declare parent levels and their rules](extension-reference.md#scope-directory-levels) for navigation and administration.

### Recording usage by scope

[Record the verified scope path](extension-reference.md#recording-usage-by-scope) for per-scope caching reports.

### Optional scope management

[Implement creation, renaming and access grants](extension-reference.md#optional-scope-management).

<details>
<summary>More reference topics</summary>

### [Supported Python imports](extension-reference.md#supported-python-imports)

### [Slack message buttons](extension-reference.md#slack-message-buttons)

### [An explicit base prompt for one invocation](extension-reference.md#an-explicit-base-prompt-for-one-invocation)

### [Walkthrough: Region and Plant](extension-reference.md#walkthrough-region-and-plant)

### [Adding a static prompt block](extension-reference.md#adding-a-static-prompt-block)

### [Adding a dynamic prompt block](extension-reference.md#adding-a-dynamic-prompt-block)

### [Adding an artifact type](extension-reference.md#adding-an-artifact-type)

### [Publishing a shared evaluation question set](extension-reference.md#publishing-a-shared-evaluation-question-set)

### [Adding a skill](extension-reference.md#adding-a-skill)

### [Adding a tool](extension-reference.md#adding-a-tool)

### [Tool source and assignment requirements](extension-reference.md#tool-source-and-assignment-requirements)

### [Complete bundled-tool disposition](extension-reference.md#complete-bundled-tool-disposition)

### [Adding a mention type](extension-reference.md#adding-a-mention-type)

### [Customer-owned toolkits](extension-reference.md#customer-owned-toolkits)

### [SugarBun sandbox](extension-reference.md#sugarbun-sandbox)

### [Adding a code-managed KB template](extension-reference.md#adding-a-code-managed-kb-template)

### [Customer / external extension](extension-reference.md#customer--external-extension)

### [Code module](extension-reference.md#code-module)

### [HTTP routes and authentication](extension-reference.md#http-routes-and-authentication)

### [Shared chat preferences](extension-reference.md#shared-chat-preferences)

### [Installation-owned system-agent relationships](extension-reference.md#installation-owned-system-agent-relationships)

### [Resource assignment and access policy](extension-reference.md#resource-assignment-and-access-policy)

### [Scope write audit and recovery](extension-reference.md#scope-write-audit-and-recovery)

### [Member discovery before runtime exchange](extension-reference.md#member-discovery-before-runtime-exchange)

### [Transactional scope reference guards](extension-reference.md#transactional-scope-reference-guards)

### [Platform model policy](extension-reference.md#platform-model-policy)

### [Extension eval environments](extension-reference.md#extension-eval-environments)

### [Extension database migrations](extension-reference.md#extension-database-migrations)

### [External content](extension-reference.md#external-content)

### [Declaring administrator settings](extension-reference.md#declaring-administrator-settings)

### [Test an extension without a database](extension-reference.md#test-an-extension-without-a-database)

### [Verifying changes](extension-reference.md#verifying-changes)

### [Installation-wide tool restrictions](extension-reference.md#installation-wide-tool-restrictions)

### [Scoped machine runtime sessions](extension-reference.md#scoped-machine-runtime-sessions)

### [Public-fetch host policy](extension-reference.md#public-fetch-host-policy)

### [Installation tenant discovery](extension-reference.md#installation-tenant-discovery)

</details>
