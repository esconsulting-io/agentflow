import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import Event, Executable
from framework.models.executable import EventType, USER_INTERACTION_EVENT_TYPES
from framework.prompts.registry import get_agent_blocks
from framework.services import question_manager as question_manager_module

pytestmark = [
    pytest.mark.unit,
]


class _UserContextProbeExecutable(Executable):
    @property
    def role(self):
        return ExecutionType.TOOL

    async def _do(self, input, context, **kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content=context.user_id)


@pytest.fixture
def reset_question_manager_singleton(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(question_manager_module, "_question_manager", None)
    monkeypatch.setattr(
        question_manager_module,
        "_question_managers_by_loop",
        question_manager_module.WeakKeyDictionary(),
    )
    monkeypatch.setattr(
        question_manager_module,
        "_question_manager_multi_worker_warning_emitted",
        False,
    )
    for env_var in ("UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS"):
        monkeypatch.delenv(env_var, raising=False)


def test_question_manager_singleton_is_thread_safe(reset_question_manager_singleton):
    def _get_manager(_: int):
        return question_manager_module.get_question_manager()

    with ThreadPoolExecutor(max_workers=8) as pool:
        managers = list(pool.map(_get_manager, range(32)))

    assert len({id(manager) for manager in managers}) == 1


def test_question_manager_warns_for_multi_worker_config(
    reset_question_manager_singleton,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    question_manager_module.get_question_manager()
    assert question_manager_module._question_manager_multi_worker_warning_emitted is True


@pytest.mark.asyncio
async def test_question_manager_is_scoped_per_event_loop(reset_question_manager_singleton):
    manager_in_primary_loop = question_manager_module.get_question_manager()

    def _get_manager_id_from_new_loop() -> int:
        async def _runner() -> int:
            return id(question_manager_module.get_question_manager())

        return asyncio.run(_runner())

    with ThreadPoolExecutor(max_workers=1) as pool:
        manager_id_in_other_loop = pool.submit(_get_manager_id_from_new_loop).result(timeout=10)

    assert manager_id_in_other_loop != id(manager_in_primary_loop)


def test_approval_escalated_event_type_is_backward_compatible():
    assert EventType("approval_escalated") == EventType.APPROVAL_ESCALATED
    assert EventType.APPROVAL_ESCALATED in USER_INTERACTION_EVENT_TYPES


def test_salesforce_available_skills_is_registered_for_runtime_injection():
    from agents import salesforce_agent as salesforce_agent_module
    from agents import research_agent as research_agent_module

    assert "available_skills" in get_agent_blocks("SalesforceAgent")
    assert "available_skills" not in salesforce_agent_module._salesforce_base_blocks
    assert "available_skills" in salesforce_agent_module.SalesforceAgent.runtime_prompt_block_builders
    assert "<datetime>" not in salesforce_agent_module.SALESFORCE_PROMPT
    assert salesforce_agent_module._prompt_result.metadata.get("agent_name") == "SalesforceAgent"
    assert research_agent_module._prompt_result.metadata.get("agent_name") == "ResearchAgent"


def test_meetings_available_skills_is_registered_for_runtime_injection():
    from agents import meetings_agent as meetings_agent_module

    assert "available_skills" in get_agent_blocks("MeetingsAgent")
    assert "available_skills" not in meetings_agent_module._meetings_base_blocks
    assert "available_skills" in meetings_agent_module.MeetingsAgent.runtime_prompt_block_builders
    assert meetings_agent_module._prompt_result.metadata.get("agent_name") == "MeetingsAgent"


def test_emails_available_skills_is_registered_for_runtime_injection():
    from agents import emails_agent as emails_agent_module

    assert "available_skills" in get_agent_blocks("EmailsAgent")
    assert "available_skills" not in emails_agent_module._emails_base_blocks
    assert "available_skills" in emails_agent_module.EmailsAgent.runtime_prompt_block_builders
    assert emails_agent_module._prompt_result.metadata.get("agent_name") == "EmailsAgent"


@pytest.mark.asyncio
async def test_executable_run_propagates_user_id_into_context():
    probe = _UserContextProbeExecutable(name="user-context-probe")
    events = []
    async for event in probe.run("hello", stream=True, verbose=False, user_id="auth0|probe-user"):
        events.append(event)

    delta_events = [event for event in events if event.type == EventType.DELTA]
    assert delta_events
    assert delta_events[0].content == "auth0|probe-user"
