AGENTFLOW_ERROR_CODE_HEADER = "X-AgentFlow-Error-Code"


def code_of(response):
    return response.json()["error"]["code"]


def stamp(response, code: str):
    response.headers[AGENTFLOW_ERROR_CODE_HEADER] = code


def build(code: str):
    return {AGENTFLOW_ERROR_CODE_HEADER: code}
