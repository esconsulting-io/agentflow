"""Extension modals open and submit inline, inside Slack's 3-second window, under the button's own boundaries."""

import asyncio
import hashlib
import hmac
import json
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.app.endpoints import slack_events
from agentflow_core.extensions.api.slack import (
    SlackViewResponse,
    register_slack_action,
    register_slack_view_action,
    register_slack_view_submission,
)
from agentflow_core.slack import actions, http_dispatcher, views
from agentflow_core.slack.http_dispatcher import SlackHttpDispatcher
from agentflow_core.slack.socket_worker import run_bolt_socket_mode_worker
from agentflow_core.slack.turn_handler import SlackAgentTurnHandler

SECRET = "tenant-secret"
OPEN = "example.move_date"
FORM = "example.move_date_form"


@pytest.fixture(autouse=True)
def isolated_registries():
    with actions.isolated_slack_actions_for_testing(), views.isolated_slack_views_for_testing():
        yield


def click(**changes):
    body = {
        "type": "block_actions",
        "team": {"id": "T123"},
        "api_app_id": "A123",
        "trigger_id": "1337.4242.abcdef0123",
        "user": {"id": "U123"},
        "channel": {"id": "C123"},
        "container": {"channel_id": "C123", "message_ts": "1737678001.123456"},
        "message": {"ts": "1737678001.123456", "thread_ts": "1737678000.123456", "user": "UBOT"},
        "actions": [{"type": "button", "action_id": OPEN, "value": "item-7", "action_ts": "1737678002.123456"}],
    }
    return {**body, **changes}


def submission(private_metadata, *, user="U123", date="2027-01-16"):
    return {
        "type": "view_submission",
        "team": {"id": "T123"},
        "api_app_id": "A123",
        "user": {"id": user},
        "view": {
            "id": "V123",
            "callback_id": FORM,
            "private_metadata": private_metadata,
            "state": {"values": {"due": {"date": {"type": "datepicker", "selected_date": date}}}},
        },
    }


class Harness:
    """Real endpoint, dispatcher and turn handler; fakes only at the Slack API and integration-store boundary."""

    def __init__(self, monkeypatch):
        self.slack_client = SimpleNamespace(views_open=AsyncMock(), chat_postEphemeral=AsyncMock())
        self.context = SimpleNamespace(
            is_mapped=True, principal_user_id="mapped-user", slack_client=self.slack_client, access_error=None
        )
        self.service = SimpleNamespace(
            bot_id=uuid.uuid4(),
            get_app_signing_secret=AsyncMock(return_value=SECRET),
            get_installation=AsyncMock(return_value=SimpleNamespace(app_id="A123", bot_user_id="UBOT")),
            get_thread_binding=AsyncMock(return_value=SimpleNamespace(conversation_id="saved-conversation")),
        )
        self.queued = []
        self.grants = []
        dispatcher = SlackHttpDispatcher(integration_service=self.service)

        async def queue(name, body):
            self.queued.append((name, body))

        monkeypatch.setattr(http_dispatcher, "enqueue_outbox", queue)
        monkeypatch.setattr(slack_events, "get_slack_integration_service", lambda _bot_id=None: self.service)
        monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", lambda _bot_id=None: dispatcher)

    def handler(self, **_kwargs):
        handler = SlackAgentTurnHandler(
            runtime_factory=AgentFlowChannelRuntimeService,
            tenant_id="tenant_a",
            slack_client=self.slack_client,
            integration_service=self.service,
        )
        handler._resolve_turn_context = AsyncMock(return_value=self.context)

        async def grant(**values):
            self.grants.append(values)

        handler._grant_thread_editor = grant
        return handler

    def post(self, payload):
        body = urlencode({"payload": json.dumps(payload)}).encode()
        timestamp = str(int(time.time()))
        digest = hmac.new(SECRET.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(slack_events.router, prefix="/api/v1")
        return TestClient(app).post(
            "/api/v1/slack/tenants/tenant_a/interactivity",
            content=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "x-slack-request-timestamp": timestamp,
                "x-slack-signature": f"v0={digest}",
            },
        )


@pytest.fixture
def harness(monkeypatch):
    built = Harness(monkeypatch)
    with http_dispatcher.slack_turn_handler_factory_for_testing(built.handler):
        yield built


def form_view():
    return {
        "type": "modal",
        "callback_id": FORM,
        "title": {"type": "plain_text", "text": "Move date"},
        "blocks": [{"type": "input", "block_id": "due", "element": {"type": "datepicker", "action_id": "date"}}],
    }


def test_view_button_opens_its_modal_inline_and_the_submission_runs_as_the_linked_user(harness):
    opened_by, submitted_by = [], []

    async def open_form(ctx):
        opened_by.append((ctx.principal_id, ctx.conversation_id, ctx.action.value))
        return form_view()

    async def save(ctx):
        submitted_by.append((ctx.principal_id, ctx.conversation_id, ctx.action.value, ctx.submission.values))
        picked = ctx.submission.values["due"]["date"]["selected_date"]
        if picked < "2027-01-01":
            return SlackViewResponse(response_action="errors", errors={"due": "Pick a later date."})
        return None

    register_slack_view_submission(FORM, save)
    register_slack_view_action(OPEN, open_form)

    response = harness.post(click())
    assert (response.status_code, response.content) == (200, b"")
    assert harness.queued == []
    assert opened_by == [("mapped-user", "saved-conversation", "item-7")]
    call = harness.slack_client.views_open.await_args.kwargs
    assert call["trigger_id"] == "1337.4242.abcdef0123"
    assert {key: value for key, value in call["view"].items() if key != "private_metadata"} == form_view()
    metadata = call["view"]["private_metadata"]

    rejected = harness.post(submission(metadata, date="2026-12-01"))
    assert (rejected.status_code, rejected.json()) == (
        200,
        {"response_action": "errors", "errors": {"due": "Pick a later date."}},
    )
    accepted = harness.post(submission(metadata))
    assert (accepted.status_code, accepted.content) == (200, b"")
    assert [entry[:3] for entry in submitted_by] == [("mapped-user", "saved-conversation", "item-7")] * 2
    assert submitted_by[1][3] == {"due": {"date": {"type": "datepicker", "selected_date": "2027-01-16"}}}
    assert harness.grants == [{"conversation_id": "saved-conversation", "principal_id": "mapped-user"}] * 2
    assert harness.queued == []

    # Another user cannot submit the modal opened by this click.
    other = harness.post(submission(metadata, user="U999"))
    assert (other.status_code, other.json()) == (200, {"ok": True})
    assert len(submitted_by) == 2
    assert harness.queued == []


def test_submission_rechecks_the_button_boundaries_before_running(harness):
    save = AsyncMock(return_value=None)
    register_slack_view_submission(FORM, save)
    register_slack_view_action(OPEN, AsyncMock(return_value=form_view()))
    harness.post(click())
    metadata = harness.slack_client.views_open.await_args.kwargs["view"]["private_metadata"]

    harness.context.is_mapped = False
    harness.context.access_error = "Link your account first."
    response = harness.post(submission(metadata))
    assert (response.status_code, response.json()) == (200, {"response_action": "clear"})
    harness.slack_client.chat_postEphemeral.assert_awaited_once_with(
        channel="C123", user="U123", text="Link your account first."
    )
    save.assert_not_awaited()
    assert harness.grants == []


def test_slow_opener_answers_503_inside_the_window_instead_of_waiting(harness, monkeypatch):
    monkeypatch.setattr(http_dispatcher, "SLACK_INLINE_RESPONSE_SECONDS", 0.05)

    async def slow(_ctx):
        await asyncio.Event().wait()  # never answers: only the inline deadline can end this
        return form_view()

    register_slack_view_submission(FORM, AsyncMock())
    register_slack_view_action(OPEN, slow)
    response = harness.post(click())
    assert response.status_code == 503
    assert response.json()["code"] == "slack_accept_timeout"
    harness.slack_client.views_open.assert_not_awaited()
    assert harness.queued == []


def test_queued_buttons_still_queue_and_never_open_views(harness):
    register_slack_action("example.choose", AsyncMock(return_value=None))
    register_slack_view_action(OPEN, AsyncMock(return_value=form_view()))
    body = click(actions=[{"type": "button", "action_id": "example.choose", "value": "x", "action_ts": "1.2"}])
    response = harness.post(body)
    assert (response.status_code, response.json()) == (200, {"ok": True})
    assert [name for name, _ in harness.queued] == ["slack_interactivity"]
    harness.slack_client.views_open.assert_not_awaited()


@pytest.mark.parametrize(
    ("view", "message"),
    [
        ({**form_view(), "type": "home"}, "of type 'modal'"),
        ({**form_view(), "callback_id": "example.unregistered"}, "registered view submission handler"),
        ({**form_view(), "private_metadata": "mine"}, "owns a Slack modal's private_metadata"),
    ],
)
def test_opened_views_must_be_submittable_modals_with_core_owned_metadata(view, message):
    register_slack_view_submission(FORM, AsyncMock())
    register_slack_view_action(OPEN, AsyncMock())
    action, _ = actions.normalize_view_action(click())
    with pytest.raises(ValueError, match=message):
        views.bind_view(view, action)


def test_registration_and_responses_are_exact():
    register_slack_action("example.choose", AsyncMock())
    with pytest.raises(ValueError, match="already has a handler"):
        register_slack_view_action("example.choose", AsyncMock())
    register_slack_view_action(OPEN, AsyncMock())
    with pytest.raises(ValueError, match="already has a handler"):
        register_slack_action(OPEN, AsyncMock())
    with pytest.raises(ValueError, match="exact lowercase"):
        register_slack_view_submission("Example.Form", AsyncMock())
    with pytest.raises(ValueError, match="errors is required"):
        SlackViewResponse(response_action="errors")
    with pytest.raises(ValueError, match="view is required"):
        SlackViewResponse(response_action="clear", view=form_view())
    assert actions.normalize_view_action(click(trigger_id=None)) is None
    assert actions.normalize_registered_action(click()) is None


async def test_socket_mode_answers_view_buttons_and_submissions_before_acknowledging(monkeypatch):
    listeners = {}

    class FakeAsyncApp:
        def __init__(self, **_kwargs):
            pass

        def _register(self, kind, name):
            def register(handler):
                listeners[(kind, name)] = handler
                return handler

            return register

        def event(self, name):
            return self._register("event", name)

        def action(self, name):
            return self._register("action", name)

        def view(self, name):
            return self._register("view", name)

    class FakeSocketModeHandler:
        def __init__(self, _app, _token):
            pass

        async def start_async(self):
            pass

        async def close_async(self):
            pass

    for name, attributes in {
        "slack_bolt": {},
        "slack_bolt.adapter": {},
        "slack_bolt.adapter.socket_mode": {},
        "slack_bolt.adapter.socket_mode.async_handler": {"AsyncSocketModeHandler": FakeSocketModeHandler},
        "slack_bolt.async_app": {"AsyncApp": FakeAsyncApp},
    }.items():
        module = ModuleType(name)
        module.__path__ = []
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    register_slack_view_submission(FORM, AsyncMock())
    register_slack_view_action(OPEN, AsyncMock())
    answers = {"view_submission": {"response_action": "errors", "errors": {"due": "Later."}}, "block_actions": {}}
    order = []

    async def inline(body):
        order.append(f"answer:{body['type']}")
        return answers[body["type"]]

    await run_bolt_socket_mode_worker(
        app_token="xapp-token", bot_token="xoxb-token", turn_handler=AsyncMock(), inline_handler=inline
    )
    acks = []

    async def ack(**kwargs):
        order.append("ack")
        acks.append(kwargs)

    await listeners[("view", FORM)]({"type": "view_submission"}, ack)
    await listeners[("action", OPEN)]({"type": "block_actions"}, ack)
    assert order == ["answer:view_submission", "ack", "answer:block_actions", "ack"]
    assert acks == [{"response_action": "errors", "errors": {"due": "Later."}}, {}]
