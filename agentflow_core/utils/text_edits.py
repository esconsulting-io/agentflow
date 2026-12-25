"""Pure exact-text replacement; persistence and freshness belong to callers."""


class ExactTextNotFound(ValueError):
    """``old_text`` does not occur in the content."""

    def __init__(self) -> None:
        super().__init__("old_text was not found")


class ExactTextAmbiguous(ValueError):
    """``old_text`` occurs more than once and a single replacement was requested."""

    def __init__(self, occurrences: int) -> None:
        super().__init__(f"old_text was found {occurrences} times")
        self.occurrences = occurrences


def replace_exact_text(content: str, old_text: str, new_text: str, *, replace_all: bool = False) -> tuple[str, int]:
    """Return the edited content and the replacement count, without guessing locations or normalizing whitespace.

    ``old_text`` must occur at least once; unless ``replace_all`` is true it must occur exactly once.

    Raises:
        ValueError: ``old_text`` is empty or ``new_text`` is not a string.
        ExactTextNotFound: ``old_text`` does not occur.
        ExactTextAmbiguous: ``old_text`` occurs more than once and ``replace_all`` is false.
    """
    if not isinstance(old_text, str) or not old_text:
        raise ValueError("old_text is required")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string")
    occurrences = content.count(old_text)
    if occurrences == 0:
        raise ExactTextNotFound()
    if occurrences > 1 and not replace_all:
        raise ExactTextAmbiguous(occurrences)
    return content.replace(old_text, new_text), occurrences
