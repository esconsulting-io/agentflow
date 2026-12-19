import assert from "node:assert/strict";
import { test } from "node:test";
import { toolsSection, toolsSectionPath, visibleCatalogRows } from "../src/lib/tools-catalog.ts";
import { parseCatalogRows } from "../src/lib/demo-tools-repository.ts";

test("Tools section links preserve unrelated parameters and use the default for unsupported sections", () => {
  assert.equal(toolsSection(""), "tools");
  assert.equal(toolsSection("?section=unknown"), "tools");
  for (const section of ["tools", "mcp-servers", "integrations"] as const) {
    assert.equal(toolsSection(`?section=${section}`), section);
    const path = toolsSectionPath(section, "?keep=selection&section=unknown");
    const url = new URL(path, "http://localhost");
    assert.equal(url.pathname, "/configuration/tools");
    assert.equal(url.searchParams.get("keep"), "selection");
    assert.equal(url.searchParams.get("section"), section === "tools" ? null : section);
  }
});

test("catalog search includes descriptions, ignores case and outer whitespace, and tool counts sort numerically", () => {
  const rows = [
    { id: "github", name: "GitHub", description: "Repository and issue tools", tools: 12 },
    { id: "linear", name: "Linear", description: "Project and issue tools", tools: 8 },
    { id: "docs", name: "Documentation", description: "Public documentation search", tools: 3 },
  ];
  assert.deepEqual(visibleCatalogRows(rows, "  REPOSITORY ", "name", "asc").map(row => row.id), ["github"]);
  assert.deepEqual(visibleCatalogRows(rows, "linear", "name", "asc").map(row => row.id), ["linear"]);
  assert.deepEqual(visibleCatalogRows(rows, "no match", "name", "asc"), []);
  assert.deepEqual(visibleCatalogRows(rows, "", "tools", "asc").map(row => row.tools), [3, 8, 12]);
  assert.deepEqual(visibleCatalogRows(rows, "", "tools", "desc").map(row => row.tools), [12, 8, 3]);
  assert.deepEqual(rows.map(row => row.tools), [12, 8, 3]);
});

test("catalog parsing distinguishes an empty list from malformed rows and preserves independent integration states", () => {
  assert.deepEqual(parseCatalogRows([], "integrations"), []);
  const row = { id: "slack", name: "Slack", description: "Messaging", installation: "Installed", credentials: "Organization · Saved", connection: "Not tested" };
  assert.deepEqual(parseCatalogRows([row], "integrations"), [row]);
  assert.throws(() => parseCatalogRows({ error: "unavailable" }, "integrations"));
  assert.throws(() => parseCatalogRows([row, row], "integrations"));
  assert.throws(() => parseCatalogRows([{ ...row, credentials: null }], "integrations"));
  const mcp = { id: "github", name: "GitHub", description: "Repositories", status: "Active", credentials: "Saved", connection: "Passed", tools: 12 };
  for (const count of ["12", -1, 1.5, NaN, Infinity]) {
    assert.throws(() => parseCatalogRows([{ ...mcp, tools: count }], "mcp-servers"));
  }
});
