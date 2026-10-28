"""User-actionable slide-preparation failures safe to expose on source jobs."""


class SlidePreparationError(ValueError):
    """A valid deck cannot finish visual preparation under the supported policy.

    Raise only with a fixed, safe diagnostic. Parser/provider exception strings
    may contain source content or implementation details and must not be copied.
    """
