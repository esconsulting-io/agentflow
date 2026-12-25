from agentflow_core.utils.http_headers import parse_retry_after


def wait_seconds(response) -> float:
    seconds = parse_retry_after(response.headers.get("retry-after"))
    return 2.0 if seconds is None else min(seconds, 15.0)


def is_throttled(response) -> bool:
    return response.status_code == 403 and "retry-after" in response.headers


def outgoing() -> dict[str, str]:
    headers = {"Retry-After": "30"}
    headers["Retry-After"] = "31"
    return headers


def millis(headers) -> str | None:
    return headers.get("retry-after-ms")


def by_keyword(response) -> float | None:
    return parse_retry_after(value=response.headers.get("Retry-After"))
