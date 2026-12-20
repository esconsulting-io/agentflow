from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from audit_navigation import _forbidden_references
from public_operation_policy import public_spec


class CoreSurfacePolicyTests(unittest.TestCase):
    def test_public_spec_removes_extension_operation_and_unreachable_components(self):
        spec = {
            "paths": {
                "/api/v1/activity/timeline": {
                    "post": {
                        "requestBody": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Extension"}}}
                        }
                    }
                },
                "/api/v1/agents": {
                    "get": {
                        "security": [{"HTTPBearer": []}],
                        "responses": {
                            "200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Core"}}}}
                        },
                    }
                },
            },
            "components": {
                "schemas": {
                    "Core": {
                        "type": "object",
                        "properties": {"child": {"$ref": "#/components/schemas/Child"}},
                    },
                    "Child": {"type": "string"},
                    "Extension": {"type": "object"},
                },
                "securitySchemes": {"HTTPBearer": {"type": "http", "scheme": "bearer"}},
            },
        }

        filtered = public_spec(spec)

        self.assertNotIn("/api/v1/activity/timeline", filtered["paths"])
        self.assertIn("/api/v1/agents", filtered["paths"])
        self.assertEqual(set(filtered["components"]["schemas"]), {"Core", "Child"})
        self.assertIn("HTTPBearer", filtered["components"]["securitySchemes"])

    def test_navigation_rejects_extension_sdk_references(self):
        forbidden = _forbidden_references(
            {"sdk/reintroduced.mdx": ("Use `client.tasks` or `client.artifacts.schedule_meeting`.")}
        )

        self.assertIn("client.tasks", forbidden)
        self.assertIn("client.artifacts.schedule_meeting", forbidden)

    def test_navigation_rejects_reintroduced_extension_page_path(self):
        forbidden = _forbidden_references({"concepts/activity.mdx": "A generic page."})

        self.assertEqual(forbidden["concepts/activity"], "concepts/activity.mdx")


if __name__ == "__main__":
    unittest.main()
