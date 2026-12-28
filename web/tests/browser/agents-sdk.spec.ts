import { agentModelPicker, modelSelectionLabel } from "./agent-create-edit/helpers";
import { enterAgentEdit } from "./agent-edit-actions";
import { expect, test } from "@playwright/test";
import { isWrite, specialistId, productId } from "../fixtures/sdk-agents-api";
import { connect } from "./sdk-workspace-fixture";
import { seedChips } from "../fixtures/sdk/chips";
import { minimalCoreResponses } from "../fixtures/sdk-response-contracts";

test("SDK optional workspace metadata, memory defaults and saved custom prompt icons survive editing", async ({ page, context }) => {
  const errors: string[] = [];page.on("pageerror", error => errors.push(error.message));
  const icon = "90000000-0000-4000-8000-000000000001";
  const { api } = await connect(context, page, undefined, api => {
    Object.assign(api.sub, { memory_policy: {} });
    Object.assign(api.configs[specialistId], { memory_policy: {} });
    seedChips(api.state, specialistId, { override: [{ icon, label: "Custom research", prompt: "Investigate this question." }, { icon: "crew-think", label: "Crew research", prompt: "Compare the sources." }] });
    const read = api.fetcher;
    api.fetcher = async (input, init) => {
      const response = await read(input, init), path = new URL(input instanceof Request ? input.url : input).pathname;
      if (!response.ok) return response;
      if (path.endsWith("/models")) return Response.json([minimalCoreResponses.model]);
      if (path.endsWith("/admin/scopes/providers")) {
        const data = await response.json();
        return Response.json({ providers: data.providers.map((provider: Record<string, unknown>) => ({ id: provider.id, provider_id: provider.provider_id, label: provider.label, display_name: provider.display_name, levels: (provider.levels as { id: string; label: string }[]).map(({ id, label }) => ({ id, label })) })) });
      }
      return response;
    };
  });
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Authoritative saved description");
  const prompts = page.getByRole("list", { name: "Starting prompts", exact: true });
  await expect(prompts).toContainText("Custom research");await expect(prompts).toContainText("Crew research");
  await enterAgentEdit(page);
  const first = prompts.getByRole("listitem").first();await first.getByRole("button", { name: /^Edit / }).click();
  await expect(first.getByRole("combobox", { name: "Icon", exact: true })).toHaveText("Saved icon");
  await first.getByRole("textbox", { name: "Label (required)", exact: true }).fill("Updated custom research");
  await page.getByRole("button", { name: "Keep prompt changes", exact: true }).click();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);
  await page.reload();await expect(prompts).toContainText("Updated custom research");
  const saved = api.calls.find(call => call.method === "PATCH" && call.path === `/api/v1/agents/${specialistId}`);
  expect(saved?.body.prompt_chips).toEqual([{ icon, label: "Updated custom research", prompt: "Investigate this question." }, { icon: "crew-think", label: "Crew research", prompt: "Compare the sources." }]);
  expect(api.calls.some(call => call.path === "/api/v1/models")).toBe(true);
  expect(errors).toEqual([]);
  await prompts.screenshot({ path: test.info().outputPath("sdk-compatible-starting-prompts.png") });
});

test("Research Agent details and assignments load with Core revision metadata", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => {
    Object.assign(api.sub, { display_name: "Research Agent", is_system_agent: true, editable: false, icon: "search", icon_display: "search" });
    Object.assign(api.configs[specialistId], { keep_messages: 20, revision: 7 });
  });
  await page.getByRole("link", { name: "Research Agent", exact: true }).click();
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await expect(description).toHaveValue("Authoritative saved description");
  await expect(description).toHaveAttribute("readonly", "");
  await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toBeDisabled();
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toHaveCount(0);
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await expect(sections.getByRole("link", { name: /Assignment count unavailable/ })).toHaveCount(0);
  await expect(sections.getByRole("link", { name: /^Tools 1$/ })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath("research-agent-settings.png") });
  await sections.getByRole("link", { name: /^Tools 1$/ }).click();
  await expect(page.getByRole("button", { name: "View Same tool name details", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Select tools", exact: true })).toHaveCount(0);
  await sections.getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("tab", { name: "Block Preview", exact: true }).click();
  await expect(page.getByRole("region", { name: "Agent instructions", exact: true })).toContainText("Authoritative saved instructions.");
  await sections.getByRole("link", { name: "Agent Settings", exact: true }).click();
  await page.reload();
  await expect(description).toHaveValue("Authoritative saved description");
  expect(api.calls.filter(isWrite)).toEqual([]);
});

test("live entry uses SDK records and scoped authorization without reading demo data", async ({ page, context }) => {
  const demoReads: string[] = [];page.on("request", request => { if (request.url().includes("/demo/")) demoReads.push(request.url()); });
  const { api } = await connect(context, page, undefined, api => api.roots.push({ ...api.roots[0], id: specialistId, name: api.sub.name, display_name: api.sub.display_name }));
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  expect(demoReads).toEqual([]);await expect(page.getByText("Demo workspace", { exact: true })).toHaveCount(0);
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  const model = agentModelPicker(page);
  await expect(modelSelectionLabel(model)).toHaveText("saved-provider-model");
  await expect(model).toBeEnabled();
  await model.focus();
  await model.press("Tab");await expect(model).not.toBeFocused();
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await expect(description).toHaveValue("Authoritative saved description");
  await expect(description).toBeEditable();
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Instructions/ }).click();
  // P09: the saved instruction text is in Block Preview; Instructions opens on Full Preview.
  await page.getByRole("tab", { name: "Block Preview", exact: true }).click();
  await expect(page.getByRole("region", { name: "Agent instructions", exact: true })).toContainText("Authoritative saved instructions.");
  expect(api.calls.some(call => call.path===`/api/v1/agents/${specialistId}`)).toBe(true);
  expect(api.calls.every(call => call.headers.get("authorization") === "Bearer local-fixture-access-token")).toBe(true);
});

test("workspace selection uses the SDK directory and guards dirty drafts before switching", async ({ page, context }) => {
  await connect(context, page, "");
  await expect(page.getByRole("heading", { name: "Choose your workspace", exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Product", exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Hierarchy provider", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Open agents", exact: true }).click();await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await enterAgentEdit(page);await page.getByRole("textbox", { name: "Name (required)", exact: true }).fill("Keep this draft");await page.getByRole("button", { name: "Change workspace", exact: true }).click();await expect(page.getByRole("dialog", { name: "Unsaved changes", exact: true })).toBeVisible();await page.getByRole("button", { name: "Close dialog", exact: true }).click();await expect(page.getByRole("textbox", { name: "Name (required)", exact: true })).toHaveValue("Keep this draft");
  await page.getByRole("button", { name: "Change workspace", exact: true }).click();await page.getByRole("button", { name: "Discard changes", exact: true }).click();await expect(page.getByRole("heading", { name: "Choose your workspace", exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "Product", exact: true }).click();await page.getByRole("option", { name: "Connected product", exact: true }).click();await page.getByRole("button", { name: "Open agents", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);expect(new URL(page.url()).searchParams.get("scopeId")).toBe(productId);
  await page.setViewportSize({ width: 390, height: 844 });await page.getByRole("button", { name: "Open navigation", exact: true }).click();await page.getByRole("button", { name: "Change workspace", exact: true }).click();await expect(page.getByRole("heading", { name: "Choose your workspace", exact: true })).toBeVisible();
});

test("an organization-scoped session identifies its tenant before and after opening agents", async ({ page, context }) => {
  const payload = Buffer.from(JSON.stringify({ "https://tokens.example.invalid/tenant": "fabrikam" })).toString("base64url");
  await connect(context, page, "", api => { api.scopeOptions.length = 0; }, "/configuration/agents", `fixture.${payload}.signature`);

  await expect(page.getByRole("heading", { name: "fabrikam", exact: true })).toBeVisible();
  await expect(page.getByText("No scopes are available below the tenant level.")).toBeVisible();
  await page.getByRole("button", { name: "Open agents", exact: true }).click();
  await expect(page.getByRole("main").getByText("fabrikam", { exact: true })).toHaveCount(0);
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  const detailHeader = page.locator("acorn-surface-header.agents-detail-header");
  await expect(detailHeader.getByRole("heading", { name: "SDK Specialist", exact: true })).toBeVisible();
  await expect(detailHeader.getByText("fabrikam", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "Product areas" }).getByText("fabrikam", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Change workspace", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Change tenant", exact: true })).toHaveCount(0);
});

test("a failed SDK save retains its draft and a retry confirms the accepted value", async ({ page, context }) => {
  const { api } = await connect(context, page);await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();await enterAgentEdit(page);const name = page.getByRole("textbox", { name: "Name (required)", exact: true });await name.fill("Retry SDK save");
  api.failures.set(`PATCH /api/v1/agents/${specialistId}`, 403);await page.getByRole("button", { name: "Save config", exact: true }).click();await expect(page.getByRole("alert")).toHaveText("Couldn’t save changes. You don’t have permission to change this agent, so nothing was saved. Your unsaved changes are still available.");await expect(name).toHaveValue("Retry SDK save");
  api.failures.clear();await page.getByRole("button", { name: "Save config", exact: true }).click();await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);await page.getByRole("button", { name: "Cancel", exact: true }).click();
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb", exact: true });
  await expect(breadcrumb.getByRole("heading", { name: "Retry SDK save", exact: true })).toBeVisible();
  // The kind badge sits beside the breadcrumb in the page header (Fix A: inside its last item it broke mid-word at phone width).
  await expect(page.locator("acorn-surface-header.agents-detail-header").getByText("Specialist", { exact: true })).toBeVisible();
});

test("managed SDK instructions stay readable and read only during config editing", async ({ page, context }) => {
  await connect(context, page, undefined, api => { api.block.source_kind = "managed_runtime";api.block.capabilities.can_edit = false; });await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();await enterAgentEdit(page);await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();await expect(page.getByRole("region", { name: "Agent instructions", exact: true })).toContainText("Authoritative saved instructions.");await expect(page.getByText("These instructions are managed and can’t be edited here.", { exact: true })).toBeVisible();await expect(page.getByRole("textbox", { name: "Agent instructions", exact: true })).toHaveCount(0);await expect(page.getByRole("button", { name: "Save instructions", exact: true })).toBeDisabled();
});

test("SDK saves remain after reload through in-memory Auth0 session restoration", async ({ page, context }) => {
  await connect(context, page);
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Name (required)", exact: true }).fill("Persisted SDK label");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();await page.reload();
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb", exact: true });
  await expect(breadcrumb.getByRole("heading", { name: "Persisted SDK label", exact: true })).toBeVisible();
  // The kind badge sits beside the breadcrumb in the page header (Fix A: inside its last item it broke mid-word at phone width).
  await expect(page.locator("acorn-surface-header.agents-detail-header").getByText("Specialist", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});

test("an unauthorized Core workspace cannot mount the catalog or fall back to demo records", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => api.failures.set("GET /api/v1/admin/scopes/providers", 403));
  // Fix A: a 403 is not a failure to retry. The page says what access is needed and offers no Retry.
  await expect(page.getByRole("alert")).toHaveText("You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.");
  await expect(page.getByRole("button", { name: "Retry workspaces", exact: true })).toHaveCount(0);
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toHaveCount(0);
  expect(api.calls.some(call => call.path === "/api/v1/agents")).toBe(false);
});

test("mismatched deep-linked scope authorization blocks all agent requests", async ({ page, context }) => {
  const { api } = await connect(context, page, "provider=standalone&scopeType=product&scopeId=90000000-0000-4000-8000-000000000099");
  await expect(page.getByRole("alert")).toHaveText("This workspace could not be authorized or loaded. Check your access and try again.");
  expect(api.calls.some(call => call.path === "/api/v1/agents")).toBe(false);
});

test("authorized product context is retained in SDK request headers and agent routes", async ({ page, context }) => {
  const { api } = await connect(context, page, `provider=standalone&scopeType=product&scopeId=${productId}`);
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/configuration/agents/${specialistId}/config\\?provider=standalone&scopeType=product&scopeId=${productId}`));
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  const request = api.calls.find(call => call.path === "/api/v1/agents")!;
  expect(request.headers.get("x-agentflow-scope-id")).toBe(productId);
  await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);
});
