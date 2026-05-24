from typing import Any

from framework.artifacts import StateAction, artifact
from framework.artifacts.state_models import DraftAgentAutomationState


@artifact(
    artifact_type="draft_agent_automation",
    label="Automation",
    icon="agentic-playbook",
    actions={"automation_created": StateAction(), "deleted": StateAction()},
    state_schema=DraftAgentAutomationState,
    backend_actions=("create", "pause", "resume", "delete"),
    requires_review=True,
    review_resolves_on=["automation_created", "deleted"],
    in_progress_status="Composing",
    description="A reusable agent automation draft the user can review, edit, and create as an Agent Playbook.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Automation Draft:**
    `<draft_agent_automation>{"name":"...","instructions":"...","schedule":"0 8 * * 1-5","timezone":"America/New_York","runImmediately":false}</draft_agent_automation>`
    Required: name, instructions, schedule, timezone.
    Optional: runImmediately, selectedTools, knowledgeBases, skills, artifacts, model, temperature, maxTokens, maxTurns, enablePlanning, enableReflection, reasoningEffort, verbose.
    Use this only for reusable recurring automations that should become Agent Playbooks with their own run history and management page.
    Do not use this for one-off follow-ups or "continue this chat later"; use `draft_scheduled_task` for that.
    Ask for missing schedule or timezone details before emitting this artifact. The user must review and create the automation from the artifact UI.
    To revise: add `id="art_xxx"` attribute.
    """
    name = content.get("name") or "Untitled automation"
    schedule = content.get("schedule")
    timezone = content.get("timezone")
    instructions = content.get("instructions") or ""
    preview = content.get("preview") or instructions
    subtitle = f"Runs {schedule}" if schedule else "Schedule pending"
    if timezone:
        subtitle = f"{subtitle} · {timezone}"

    return {
        "title": name,
        "subtitle": subtitle,
        "name": name,
        "instructions": instructions,
        "schedule": schedule,
        "timezone": timezone,
        "run_immediately": bool(content.get("runImmediately") or content.get("run_immediately")),
        "preview": str(preview)[:240],
    }
