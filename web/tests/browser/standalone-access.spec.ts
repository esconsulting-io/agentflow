import {agentWire} from '../fixtures/sdk3-contract.ts';
import { expect, test } from "@playwright/test";
import { connect } from "./sdk-workspace-fixture";

test("one login switches from tenant administration to a team-scoped agent catalog", async ({ context, page }) => {
  const levels = [
    { id: "product", label: "Products", parent_level_id: null },
    { id: "division", label: "Divisions", parent_level_id: "product" },
    { id: "team", label: "Teams", parent_level_id: "division" },
  ];
  const refs = levels.map(({ id }) => ({ provider: "standalone", scope_type: id, scope_id: `${id}-one` }));
  let unblockLateCatalog!: () => void;
  const lateCatalog = new Promise<void>(resolve => { unblockLateCatalog = resolve; });
  let catalogs = 0;
  const requests: Array<{ path: string; tenant: string | undefined; auth: string | undefined }> = [];
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
  });
  await page.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const headers = request.headers();
    const path = url.pathname.split("/api/v1")[1];
    requests.push({ path, tenant: headers["x-agentflow-tenant"], auth: headers.authorization });
    if (path === "/standalone/access/tenants") {
      return route.fulfill({ json: [{ tenant: "tenant_a", role: "admin" }, { tenant: "tenant_b", role: "member" }] });
    }
    if (path === "/standalone/access/scopes") {
      const index = levels.findIndex(level => level.id === url.searchParams.get("parent_type")) + 1;
      return route.fulfill({ json: {
        levels, items: [{ ref: refs[index], parent_ref: refs[index - 1] ?? null, display_name: `Fixture ${levels[index].id}`, disabled: index < 2 }],
      } });
    }
    if (path === "/auth/runtime/exchange") {
      expect(headers["x-agentflow-scope-id"]).toBe("team-one");
      return route.fulfill({ json: {
        accessToken: "scoped-session", tenant: "tenant_b", scopedContext: {
          scopePath: refs.map(ref => ({ provider: ref.provider, scopeType: ref.scope_type, scopeId: ref.scope_id })),
        },
      } });
    }
    if (path === "/agents" && headers.authorization === "Bearer scoped-session") {
      if (++catalogs === 1) return route.fulfill({ json: [agentWire({ id: "agent-one", name: "Scoped Agent" })] });
      await lateCatalog;
      return route.fulfill({ json: [{ id: "stale-agent", name: "Stale Agent" }] }).catch(() => {});
    }
    await route.fallback();
  });

  async function choose(label: string, option: string) {
    await page.getByRole("combobox", { name: label, exact: true }).click();
    await page.getByRole("option", { name: option, exact: true }).click();
  }

  const connection = await connect(context, page, "", undefined, "/");
  await choose("Tenant", "tenant_a · Admin");
  await page.getByRole("button", { name: "Open tenant" }).click();
  await expect(page.getByRole("heading", { name: "tenant_a", exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Hierarchy provider", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Open agents", exact: true }).click();
  await expect(page.getByRole("link", { name: "SDK Coordinator", exact: true })).toBeVisible();
  expect(requests.some(request => request.tenant === "tenant_a" && request.path === "/agents")).toBe(true);
  const mobileNavigation = page.getByRole("button", { name: "Open navigation", exact: true });
  if (await mobileNavigation.isVisible()) await mobileNavigation.click();
  else await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await page.getByRole("button", { name: "Change tenant" }).filter({ visible: true }).click();
  await expect(page.getByRole('link', { name: 'SDK Coordinator', exact: true })).toHaveCount(0);
  await choose("Tenant", "tenant_b · Member");
  await page.getByRole("button", { name: "Open tenant" }).click();
  await expect(page.getByRole("button", { name: "Manage scopes" })).toHaveCount(0);
  await choose("Products", "Fixture product · Browse only");
  await choose("Divisions", "Fixture division · Browse only");
  await expect(page.getByRole("button", { name: "Open scoped agents" })).toBeDisabled();
  await choose("Teams", "Fixture team");
  await page.getByRole("button", { name: "Open scoped agents" }).click();
  await expect(page.getByText("Scoped Agent", { exact: true })).toBeVisible();
  expect(requests.find(request => request.path === "/auth/runtime/exchange")).toMatchObject({
    tenant: "tenant_b", auth: "Bearer local-fixture-access-token",
  });
  expect(requests.find(request => request.path === "/agents" && request.auth === "Bearer scoped-session")?.tenant).toBeUndefined();
  await page.getByRole("button", { name: "Open scoped agents" }).click();
  try {
    await expect.poll(() => catalogs).toBe(2);
    await page.getByRole("button", { name: "Change tenant" }).click();
  } finally { unblockLateCatalog(); }
  await expect(page.getByText("Scoped Agent", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Stale Agent", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Choose your tenant" })).toBeVisible();
  expect(connection.auth.tokenRequests()).toBe(1);
});
