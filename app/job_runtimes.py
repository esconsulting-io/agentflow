"""Registers the app-owned agent-turn entry points that framework job processors call."""

from app.endpoints.evals import process_evaluation_run_job
from app.teams_runtime import run_teams_turn
from framework.evals.run_job import register_evaluation_run_job_processor
from framework.teams.jobs import register_teams_turn_runner


def register_app_job_runtimes() -> None:
    register_evaluation_run_job_processor(process_evaluation_run_job)
    register_teams_turn_runner(run_teams_turn)
