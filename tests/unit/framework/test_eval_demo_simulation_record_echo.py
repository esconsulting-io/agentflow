"""The legacy demo simulation echoes each update_records row with a neutral persistence flag."""

from agentflow_core.evals.demo_simulation import simulate_interaction
from agentflow_core.evals.environments import EvalEnvironmentInteractionRequest


def test_update_records_echo_reports_each_record_as_persisted_under_a_neutral_key():
    outcome = simulate_interaction(
        EvalEnvironmentInteractionRequest(
            eval_environment="core",
            tool_name="update_records",
            arguments={"object_type": "accounts", "updates": [{"record_id": "acme", "fields": {"stage": "won"}}]},
            matched_access="write",
            matched_result={"object_type": "accounts", "results": []},
            matched_state_updates={"accounts": {}},
            initial_state={"accounts": {"acme": {"name": "Acme Corp"}}},
            session_state={},
        )
    )

    assert outcome is not None
    assert outcome.result["results"] == [
        {
            "index": 0,
            "ok": True,
            "persisted": True,
            "outcome_unknown": False,
            "id": "acme",
            "error": None,
            "name": "Acme Corp",
            "fields": {"stage": "won"},
        }
    ]
    assert outcome.state_updates == {"accounts": {"acme": {"stage": "won"}}}
