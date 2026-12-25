"""Helpers for preserving LiteLLM's typed exception surface."""

from functools import lru_cache


@lru_cache(maxsize=1)
def litellm_exception_types() -> tuple[type[BaseException], ...]:
    """Return LiteLLM-defined exception classes."""
    import litellm.exceptions as litellm_exceptions  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors

    return tuple(
        value
        for value in vars(litellm_exceptions).values()
        if isinstance(value, type)
        and issubclass(value, Exception)
        and getattr(value, "__module__", "") == "litellm.exceptions"
    )


def is_litellm_exception(exc: BaseException) -> bool:
    """True when *exc* is one of LiteLLM's provider/budget exception classes."""
    return isinstance(exc, litellm_exception_types())
