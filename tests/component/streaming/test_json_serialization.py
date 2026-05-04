from datetime import datetime, timezone

from pydantic import BaseModel
import pytest

from framework.models.executable import Event
from framework.utils.sse import safe_json_serialize

# Mark all tests in this module
pytestmark = [pytest.mark.core]


def test_safe_json_serialize_dict_and_list():
    """safe_json_serialize should return full structures, not just keys."""
    original_dict = {"location": "Boston", "temp": 25.0}
    original_list = [1, 2, {"a": 3}]

    assert safe_json_serialize(original_dict) == original_dict
    assert safe_json_serialize(original_list) == original_list


def test_event_content_serialization():
    """Event content should remain intact after safe serialization."""
    content = {"result": {"foo": "bar"}}
    event = Event.delta(call_id="test", content=content)

    serialized_content = safe_json_serialize(event.content)
    assert serialized_content == content
    # Ensure nested dict preserved
    assert serialized_content["result"]["foo"] == "bar"


def test_safe_json_serialize_pydantic_model_dump_is_json_safe():
    class ToolPayload(BaseModel):
        created_at: datetime
        tags: set[str]

    serialized = safe_json_serialize(ToolPayload(created_at=datetime(2026, 5, 3, tzinfo=timezone.utc), tags={"b", "a"}))

    assert serialized["created_at"] == "2026-05-03T00:00:00Z"
    assert sorted(serialized["tags"]) == ["a", "b"]
