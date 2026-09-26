"""Test-only in-memory adapter for pure eval-environment behavior tests."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from framework.evals import dispatcher
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import EvalEnvironmentContribution, eval_environment_registry


def register_test_eval_environment(monkeypatch: Any, environment_root: Path) -> None:
    """Register ``environment_root/ENVIRONMENT.json`` under its directory name for one test."""
    register_builtin_eval_environments()
    monkeypatch.setattr(eval_environment_registry, "_environments", dict(eval_environment_registry._environments))
    eval_environment_registry.register(
        EvalEnvironmentContribution(name=environment_root.name, environment_root=environment_root.resolve())
    )


def install_in_memory_eval_environment_dispatcher(monkeypatch: Any) -> None:
    sessions: dict[tuple[str, str], dispatcher._EvalSession] = {}

    async def dispatch_eval_environment_tool(
        *,
        eval_environment: str,
        conversation_id: str | None,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        environment, exact_conversation_id = dispatcher._validated_dispatch_environment(
            eval_environment=eval_environment,
            conversation_id=conversation_id,
            tool_name=tool_name,
        )
        key = (eval_environment, exact_conversation_id)
        session = sessions.setdefault(key, dispatcher._EvalSession())
        return dispatcher._dispatch_in_session(
            environment,
            session,
            conversation_id=exact_conversation_id,
            tool_name=tool_name,
            arguments=arguments,
        )

    async def eval_environment_state_snapshot(eval_environment: str, conversation_id: str) -> dict[str, Any]:
        environment = dispatcher._load_environment(eval_environment)
        state = deepcopy(environment.initial_state)
        session = sessions.get((eval_environment, conversation_id))
        if session is not None:
            dispatcher._deep_merge_state(state, session.state_updates)
        return state

    monkeypatch.setattr(dispatcher, "dispatch_eval_environment_tool", dispatch_eval_environment_tool)
    monkeypatch.setattr(dispatcher, "eval_environment_state_snapshot", eval_environment_state_snapshot)
