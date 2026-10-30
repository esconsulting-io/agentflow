"""Scope guard requests reject altered identifiers rather than repairing them."""

import uuid

from pydantic import ValidationError
import pytest

from framework.plugins.contracts import ScopeRef, ScopeWriteRequest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("related_id", ["", " padded "])
def test_scope_write_request_rejects_invalid_related_id(related_id: str) -> None:
    scope = ScopeRef(provider="directory", scope_type="node", scope_id=str(uuid.uuid4()))
    with pytest.raises(ValidationError, match="related scope ids must be non-empty and unpadded"):
        ScopeWriteRequest(scope=scope, related_scope_ids=(related_id,))


def test_scope_write_request_rejects_padded_owner_reference() -> None:
    scope = ScopeRef(provider="directory", scope_type="node", scope_id=f" {uuid.uuid4()} ")
    with pytest.raises(ValidationError, match="scope reference fields cannot be padded"):
        ScopeWriteRequest(scope=scope)
