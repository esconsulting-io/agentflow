from __future__ import annotations

from agentflow_core.app.asgi import app
from agentflow_core.guardrails.definitions import load_guardrail_definitions


def test_no_built_in_slug_is_shadowed_by_a_guardrail_sub_path() -> None:
    """Static ``/guardrails/<segment>`` routes match before ``/guardrails/{guardrail_id}``, so those segments are
    reserved: a built-in with such a slug could never be read, edited or deleted."""
    prefix = "/api/v1/guardrails/"
    segments = {
        route.path.removeprefix(prefix).split("/")[0]
        for route in app.routes
        if getattr(route, "path", "").startswith(prefix) and not route.path.removeprefix(prefix).startswith("{")
    }
    assert "models" in segments
    assert not segments & {definition.slug for definition in load_guardrail_definitions()}
