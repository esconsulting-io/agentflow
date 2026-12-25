from collections import UserDict, UserList
import hashlib
import json

import pytest

from agentflow_core.usage_contracts.canonical_json import canonical_json_digest, validate_canonical_json_keys


@pytest.mark.parametrize(
    "payload",
    (
        {1: "coerced"},
        {"nested": {False: "coerced"}},
        {"items": [{"valid": "value"}, {2: "coerced"}]},
    ),
)
def test_canonical_json_digest_rejects_non_string_mapping_keys(payload: object) -> None:
    with pytest.raises(TypeError, match="mapping keys must be strings"):
        canonical_json_digest(payload)  # type: ignore[arg-type]


@pytest.mark.parametrize("payload", (UserDict({1: "invalid"}), UserList([{False: "invalid"}])))
def test_key_validation_keeps_custom_container_checks(payload: object) -> None:
    with pytest.raises(TypeError, match="mapping keys must be strings"):
        validate_canonical_json_keys({"custom": payload})


def test_key_validation_preserves_nested_path_and_encoder_cycle_rejection() -> None:
    with pytest.raises(TypeError, match=r"at \$\.items\[1\]"):
        validate_canonical_json_keys({"items": [None, {1: "invalid"}]})
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValueError, match="Circular reference"):
        canonical_json_digest(cyclic)
    shared = {"scalar": "unchanged"}
    payload = {"items": [shared, shared], "number": 1.5, "flag": False}
    expected = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert canonical_json_digest(payload) == expected
