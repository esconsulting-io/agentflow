def require_agent_id(value: object) -> str:  # expect: ORG-2/local-string-validator
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("agent_id must be an exact non-empty string")
    return value


def clean_label(value: object) -> str:  # expect: ORG-2/local-string-validator
    if not isinstance(value, str):
        raise TypeError("label must be a string")
    return value.strip()


def tenant_label(validation, value: object) -> str:
    return validation.require_non_empty_str(value)  # expect: ORG-2/local-string-validator
