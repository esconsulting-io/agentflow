"""Registers the app-owned agent-turn entry points that framework job processors call."""

from app.agent_lab_lane_runtime import process_agent_lab_lane_job
from app.endpoints.evals import process_evaluation_run_job
from app.foreground_approval_runtime import process_foreground_approval_job
from app.foreground_continuation_runtime import process_foreground_continuation_job
from app.teams_runtime import run_teams_turn
from framework.evals.run_job import register_evaluation_run_job_processor
from framework.services.agent_lab_dispatch_jobs import register_lab_lane_job_processor
from framework.services.foreground_approvals import register_foreground_approval_processor
from framework.services.foreground_continuations import register_foreground_continuation_processor
from framework.teams.jobs import register_teams_turn_runner


def register_app_job_runtimes() -> None:
    register_lab_lane_job_processor(process_agent_lab_lane_job)
    register_foreground_approval_processor(process_foreground_approval_job)
    register_foreground_continuation_processor(process_foreground_continuation_job)
    register_evaluation_run_job_processor(process_evaluation_run_job)
    register_teams_turn_runner(run_teams_turn)
