from __future__ import annotations

import pytest

from framework.batch import processor

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_optional_bool_from_payload_accepts_only_booleans() -> None:
    assert processor._optional_bool_from_payload(None, "persist_trace_phases") is False  # noqa: SLF001
    assert processor._optional_bool_from_payload(True, "persist_trace_phases") is True  # noqa: SLF001
    assert processor._optional_bool_from_payload(False, "persist_trace_phases") is False  # noqa: SLF001

    with pytest.raises(ValueError, match="persist_trace_phases must be a boolean"):
        processor._optional_bool_from_payload(1, "persist_trace_phases")  # noqa: SLF001
