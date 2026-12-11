"""Translate Core's SSE data schema into the Python generator's protocol options."""

import json
from pathlib import Path
import sys

spec = json.loads(Path(sys.argv[1]).read_bytes())
protocols = {}
for path, item in spec["paths"].items():
    for method, operation in item.items():
        media = operation.get("responses", {}).get("200", {}).get("content", {})
        schema = media.get("text/event-stream", {}).get("x-sse-data-schema")
        if schema:
            resource = operation["tags"][0].replace("-", "_")
            pointer = path.replace("~", "~0").replace("/", "~1")
            protocols[f"{resource}.{operation['operationId']}"] = {
                "kind": "sse",
                "operation": f"/paths/{pointer}/{method}",
                "media": "text/event-stream",
                "event_schema": {"pointer": schema["$ref"].removeprefix("#")},
                "completion": {"kind": "eof"},
            }
print(json.dumps(protocols))
