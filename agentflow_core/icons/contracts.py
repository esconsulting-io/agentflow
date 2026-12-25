"""Exact icon selections: a built-in key or a canonical tenant asset UUID."""

import re
from typing import Annotated

from pydantic import AfterValidator, StrictStr

from agentflow_core.ui_icon_contract import UI_ICON_KEYS
from agentflow_core.utils.validation import is_exact_str

ICON_ASSET_ID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MAX_ICON_UPLOAD_BYTES = 1024 * 1024
MAX_ICON_PNG_BYTES = 256 * 1024
MAX_TENANT_ICONS = 100
MAX_ICON_NAME_LENGTH = 100


def is_icon_asset_id(value: str) -> bool:
    return re.fullmatch(ICON_ASSET_ID_PATTERN, value) is not None


def validate_icon_selection(value: str) -> str:
    if value not in UI_ICON_KEYS and not is_icon_asset_id(value):
        raise ValueError("Choose a supported built-in icon or an icon from this tenant's library.")
    return value


IconSelection = Annotated[StrictStr, AfterValidator(validate_icon_selection)]


def validate_icon_name(value: str) -> str:
    if not is_exact_str(value):
        raise ValueError("Choose an icon name without leading or trailing whitespace.")
    if len(value) > MAX_ICON_NAME_LENGTH:
        raise ValueError(f"Icon names must be at most {MAX_ICON_NAME_LENGTH} characters.")
    return value
