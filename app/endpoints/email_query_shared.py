from pydantic import BaseModel

def _build_fetch_related_emails_query(*, include_snippet: bool) -> str:
    snippet_field = "\n    snippet" if include_snippet else ""
    return f"""
query FetchEmails($input: FetchEmailsInput) {{
  fetchEmails(input: $input) {{
    id
    messageId
    subject{snippet_field}
    messageTimestamp
    direction
    from {{
      email
    }}
    to {{
      email
    }}
  }}
}}
"""


FETCH_RELATED_EMAILS_QUERY = _build_fetch_related_emails_query(include_snippet=True)
FETCH_RELATED_EMAILS_TIMELINE_QUERY = _build_fetch_related_emails_query(include_snippet=False)


class RelatedEmailRecipient(BaseModel):
    email: str | None = None


def normalize_ids(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [value.strip() for value in values if isinstance(value, str) and value.strip()]


def normalize_emails(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [
        value.strip().lower()
        for value in values
        if isinstance(value, str) and value.strip()
    ]
