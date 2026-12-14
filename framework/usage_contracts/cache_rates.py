"""Published cache ceilings shared by token pricing and saved provider attempts."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Literal

CacheBucket = Literal["cached", "cache_write"]
# Anthropic's published 1-hour cache-write rate, as a multiple of input. One
# owner: it is both the exact price of a 1h write on a model that publishes
# cache creation, and -- being the priciest published cache write anywhere --
# the conservative ceiling for an unpublished cache-write bucket.
_ANTHROPIC_1H_CACHE_WRITE_INPUT_MULTIPLIER = Decimal(2)
# Ceiling of each cache bucket expressed as a multiple of the model's input rate.
# A cached read is a discount on an input token, so a full input token is its
# strict upper bound. Billing an unpublished bucket at its ceiling can only
# overstate spend, never understate it.
_CONSERVATIVE_CACHE_RATE_MULTIPLIERS: Mapping[CacheBucket, Decimal] = {
    "cached": Decimal(1),
    "cache_write": _ANTHROPIC_1H_CACHE_WRITE_INPUT_MULTIPLIER,
}


def conservative_cache_rate(bucket: CacheBucket, *, input_rate: Decimal) -> Decimal:
    """Return the ceiling price of one unpublished cache bucket.

    One owner for the ceiling, shared by the two places an unpublished bucket
    can surface: :func:`compute_cost`, which prices against the model registry,
    and provider rate-card settlement, where the captured card simply has no
    entry for a bucket the provider does not publish. Both must reach the same
    number and both must flag the result as an estimate rather than a price.
    """
    return input_rate * _CONSERVATIVE_CACHE_RATE_MULTIPLIERS[bucket]
