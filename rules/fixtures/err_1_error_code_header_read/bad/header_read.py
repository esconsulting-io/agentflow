AGENTFLOW_ERROR_CODE_HEADER = "X-AgentFlow-Error-Code"


def code_of(response):
    first = response.headers.get("x-agentflow-error-code")  # expect: ERR-1/error-code-header-read
    return first or response.headers[AGENTFLOW_ERROR_CODE_HEADER]  # expect: ERR-1/error-code-header-read
