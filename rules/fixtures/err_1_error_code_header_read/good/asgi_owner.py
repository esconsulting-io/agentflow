# path: app/asgi.py
def envelope_code(response):
    return response.headers.get("x-agentflow-error-code")
