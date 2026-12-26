# Unreleased extension reference additions

The extension reference is published under [`guides/extensions/`](guides/extensions/descriptor.mdx). This file holds
only the parts that describe behaviour no release ships yet: `agentflow extension new` (with `--agent-id`),
`ExtensionCheckResult.names` and Slack modals (`af.slack.view_action`, `af.slack.view_submission`). Published `.mdx`
pages go live on merge, so this material moves into them once a release ships these features. Do not duplicate published reference content here.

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

## Slack modals: `af.slack.view_action` and `af.slack.view_submission`

A queued button (`af.slack.action`) runs on the durable Slack job, long after the 3 seconds in which Slack accepts a
click's `trigger_id`. A **view action** is a message button that opens a modal instead. Core answers it inline,
without queueing a job: it applies the same checks as a queued button (enabled installation, a linked or verified
user, the bot's own message in a thread the bot already owns), calls the extension's opener, and calls `views.open`
with the click's `trigger_id`. The opener gets the same `SlackActionContext` as a queued button handler and returns a
`modal` view, or `None` to open nothing.

Submitting the modal reaches the handler registered for the view's `callback_id`. Core stamps the opening click
into the view's `private_metadata`. On submit it reads the click back, checks that the same user in the same workspace
submitted it, applies the button checks again and grants that user thread-editor access. The handler then runs as the
linked user (`ctx.principal_id`) with the opening click (`ctx.action`) and the submitted input state
(`ctx.submission.values`, by block ID and then action ID). It returns `None` to close the modal or a
`SlackViewResponse`: `errors` (per block ID), `update`, `push` or `clear`.

```python
from datetime import date

from agentflow_core.extensions import AgentFlowAPI
from agentflow_core.extensions.api.slack import (
    SlackActionContext,
    SlackViewResponse,
    SlackViewSubmissionContext,
)

MOVE_DATE = "example.move_date"
MOVE_DATE_FORM = "example.move_date_form"


async def open_move_date(ctx: SlackActionContext) -> dict:
    # Read only what the form needs: this runs inside Slack's 3-second trigger window.
    return {
        "type": "modal",
        "callback_id": MOVE_DATE_FORM,
        "title": {"type": "plain_text", "text": "Move date"},
        "submit": {"type": "plain_text", "text": "Save"},
        "blocks": [
            {
                "type": "input",
                "block_id": "due",
                "label": {"type": "plain_text", "text": "New date"},
                "element": {"type": "datepicker", "action_id": "date"},
            }
        ],
    }


async def save_move_date(ctx: SlackViewSubmissionContext) -> SlackViewResponse | None:
    picked = ctx.submission.values["due"]["date"]["selected_date"]
    if date.fromisoformat(picked) < date.today():
        return SlackViewResponse(response_action="errors", errors={"due": "Pick a date from today on."})
    item_id = ctx.action.value  # the opening button's value; check it against your record before you write
    await ctx.slack_client.chat_postMessage(
        channel=ctx.action.channel_id, thread_ts=ctx.action.thread_ts, text=f"Moved {item_id} to {picked}."
    )
    return None


def setup(af: AgentFlowAPI) -> None:
    af.slack.view_submission(MOVE_DATE_FORM, save_move_date)
    af.slack.view_action(MOVE_DATE, open_move_date)
```

- The button in the message is a normal Block Kit `button` with `action_id` set to the view action's ID. Its `value`
  (1 to 2000 characters) carries the record the modal acts on. Action IDs and callback IDs follow the queued-action
  rule: lowercase, at most 255 characters, namespaced. An action ID is either queued or a view action, never both.
- Core owns `private_metadata`. A view that sets it, or whose `callback_id` has no registered submission handler, is
  rejected. `update` and `push` views follow the same rule and stay bound to the opening click.
- Each inline step has a 2.5-second budget. Past it, Core answers HTTP 503 (`slack_accept_timeout`), or leaves a Socket
  Mode delivery unacknowledged, and Slack shows the user an error and leaves the modal open. A submission handler must therefore finish its write well inside the
  window, and it must be idempotent: a timed-out handler may already have written.
- Both the HTTP interactivity routes and Socket Mode answer inline. Socket Mode registers listeners for the view
  actions and callback IDs the loaded extensions registered at startup.
- A user who is not linked when they submit gets the same ephemeral notice as for a button, and the modal closes.
  To continue the agent conversation after a submission, post to the thread (`ctx.action.thread_ts`).
