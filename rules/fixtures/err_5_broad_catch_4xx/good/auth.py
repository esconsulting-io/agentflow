from agentflow_core.app.api_errors import ApiError


class InvalidToken(Exception):
    pass


def verify(token: str, verifier) -> dict:
    try:
        return verifier.decode(token)
    except InvalidToken as exc:
        raise ApiError(401, "auth.invalid_token", "invalid token") from exc
    except Exception as exc:
        raise ApiError(503, "auth.unavailable", "authentication is unavailable") from exc
