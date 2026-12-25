from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.evaluation_chat_wait import evaluation_attempt_error
from agentflow_core.error_codes import ErrorCode


def test_chat_failure_correlates_attempt_without_disclosing_private_cause():
    try:
        try:
            raise TimeoutError("private provider payload")
        except TimeoutError as cause:
            raise ApiError(500, ErrorCode.AGENT_CHAT_FAILED, "Internal error") from cause
    except ApiError as error:
        assert evaluation_attempt_error(error, "a1") == f"{ErrorCode.AGENT_CHAT_FAILED}: TimeoutError (attempt a1)"
