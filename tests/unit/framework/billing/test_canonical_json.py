import pytest

from framework.billing.canonical_json import canonical_json_digest

pytestmark = pytest.mark.unit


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


def test_canonical_json_digest_accepts_nested_string_keyed_mappings() -> None:
    assert canonical_json_digest({"nested": {"1": "preserved"}}) == canonical_json_digest(
        {"nested": {"1": "preserved"}}
    )
