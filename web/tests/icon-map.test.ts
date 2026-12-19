import assert from "node:assert/strict";
import { test } from "node:test";
import { tablerIconPath } from "@esconsulting-io/acorn-ui-elements";
import { appIconPaths } from "../src/lib/app-icon-paths.ts";
import { chatArtifactIcon } from "../src/lib/icons.ts";
import iconMap from "../src/lib/icon-map.json" with { type: "json" };

test("concept and artifact icon mappings resolve to supported artwork", () => {
  for (const [concept, name] of Object.entries(iconMap.concepts)) {
    const needsNativeIcon = concept.startsWith("field.") || concept === "action.configure";
    if (!needsNativeIcon && Object.hasOwn(appIconPaths, name)) continue;
    assert.doesNotThrow(() => tablerIconPath(name as Parameters<typeof tablerIconPath>[0]), `${concept}: ${name}`);
  }
  for (const type of Object.keys(iconMap.chatArtifacts)) {
    assert.doesNotThrow(() => chatArtifactIcon(type), type);
  }
  assert.ok((chatArtifactIcon("constructor") as { href: string }).href.endsWith("#file-description"));
  assert.ok((chatArtifactIcon("custom_chart") as { href: string }).href.endsWith("#chart-bar"));
});
