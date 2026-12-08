from datetime import datetime, timezone


def utc_now_naive() -> datetime:  # expect: DATA-2/naive-clock
    return datetime.now(timezone.utc).replace(tzinfo=None)
