from email.utils import parsedate_to_datetime


def wait_seconds(response) -> float:
    raw = response.headers.get("retry-after")  # expect: ORG-2/retry-after-parser
    try:
        return float(raw)
    except ValueError:
        return 2.0


def wait_until(response):
    return parsedate_to_datetime(response.headers["Retry-After"])  # expect: ORG-2/retry-after-parser


def wait_default(headers) -> int:
    return int(headers.get("Retry-After", "1"))  # expect: ORG-2/retry-after-parser


def parse_retry_after(value: str | None) -> float | None:  # expect: ORG-2/retry-after-parser
    return float(value) if value else None
