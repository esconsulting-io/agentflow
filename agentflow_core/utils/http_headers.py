"""HTTP header values shared by every outbound client: the one ``Retry-After`` parser."""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import math
import re

from agentflow_core.utils.datetime_utils import utc_now_aware

# RFC 9110 section 10.2.3 delay-seconds is 1*DIGIT. LLM gateways also send a decimal fraction ("2.5"), which is
# accepted; signs, exponents, "inf"/"nan" and non-ASCII digits are not.
_DELAY_SECONDS = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait from a ``Retry-After`` value (delay-seconds or an HTTP-date); ``None`` if it is neither.

    A date in the past is 0 and a delay too large to represent is ``None``. A date without a zone (``-0000``) is
    not an HTTP-date and gives ``None``.
    """
    if value is None:
        return None
    stripped = value.strip()
    if _DELAY_SECONDS.fullmatch(stripped):
        seconds = float(stripped)
        return seconds if math.isfinite(seconds) else None
    try:
        moment = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, OverflowError):
        return None
    if moment.tzinfo is None:
        return None
    return max(0.0, (moment - utc_now_aware()).total_seconds())
