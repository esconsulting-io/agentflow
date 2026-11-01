"""Pure, unique exact-text replacement; persistence and freshness belong to callers."""


def replace_unique_text(content: str, old_text: str, new_text: str) -> str:
    """Return a candidate without guessing locations or normalizing whitespace."""
    if not isinstance(old_text, str) or not old_text:
        raise ValueError("old_text is required")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string")
    occurrences = content.count(old_text)
    if occurrences == 0:
        raise ValueError("old_text was not found in the content")
    if occurrences > 1:
        raise ValueError("old_text appears multiple times; provide a more specific edit")
    return content.replace(old_text, new_text, 1)
