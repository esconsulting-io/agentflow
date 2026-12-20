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

for (const depth of [1, 2, 3, 4]) test(`fixed sign-in with ${depth} levels keeps entry subject to runtime authorization`, async ({page, context}) => {
  const levels = ["Region","Plant","Line","Station"].slice(0,depth).map((label,index,labels) => ({
    id:label.toLowerCase(), label, parent_level_id:labels[index-1]?.toLowerCase() ?? null, can_enter:index === depth-1,
  }));
  const refs = levels.map(level => ({provider:"places",scope_type:level.id,scope_id:level.id+"1"}));
  const paths: string[] = [];
  await page.route("**/api/runtime-config",async route => {
    const config = await (await route.fetch()).json();
    config.agentflow.tenantSwitching = true;
    await route.fulfill({json:config});
  });
  await page.route("**/api/agentflow/api/v1/**",async route => {
    const request = route.request(), url = new URL(request.url());
    const path = url.pathname.split("/api/v1")[1];
    paths.push(path);
    expect(request.headers()["x-agentflow-tenant"]).toBeUndefined();
    if (path === "/tenants") return route.fulfill({status:501,json:{code:"discovery_not_supported"}});
    if (path === "/scopes") {
      const index = refs.findIndex(ref => ref.scope_id === url.searchParams.get("parent_id"))+1;
      expect(url.searchParams.get("parent_type")).toBe(levels[index].parent_level_id);
      const item = {ref:refs[index],parent_ref:refs[index-1] ?? null,disabled:false,display_name:["Europe","Springfield","B","West"][index]};
      return route.fulfill({json:{levels,items:[{...item,ref:{...item.ref,scope_id:"closed"},display_name:"Closed",disabled:true},item],truncated:index===0}});
    }
    expect(path).toBe("/auth/runtime/exchange");
    const ref = refs.at(-1)!;
    expect(request.postDataJSON()).toEqual({scope:{provider:ref.provider,scopeType:ref.scope_type,scopeId:ref.scope_id}});
    await route.fulfill({status:403,json:{code:"runtime_grant_denied"}});
  });
  await connect(context,page,"provider=places&scopeType=plant&scopeId=missing");
  await expect(page.getByText(/scope link can’t be verified/)).toBeVisible();
  await expect(page.getByText(/first 500/)).toBeVisible();
  const enter = page.getByRole("button",{name:"Open scoped agents"});
  for (const [index,level] of levels.entries()) {
    await expect(enter).toBeDisabled();
    const choice = page.getByRole("combobox",{name:level.label,exact:true});
    await choice.press("Enter");
    const closed = page.getByRole("option", { name: /Closed/ });
    if (index === depth - 1) await expect(closed).toBeDisabled();
    else await expect(closed).toBeEnabled();
    if (index===1) await expect(page.getByRole("option",{name:"Europe / Springfield"})).toBeVisible();
    await page.keyboard.press("End");
    await page.keyboard.press("Enter");
  }
  await expect(enter).toBeEnabled();
  await enter.press("Enter");
  await expect(page.getByText(/don’t have access to this scope/)).toBeVisible();
  expect(paths).toEqual(["/tenants",...levels.map(()=>"/scopes"),"/auth/runtime/exchange"]);
});

test("a member can browse a disabled Region and Area to open only their Plant", async ({ context, page }) => {
  const levels = ["Region", "Area", "Plant"].map((label, index, labels) => ({
    id: label.toLowerCase(), label, parent_level_id: labels[index - 1]?.toLowerCase() ?? null, can_enter: true,
  }));
  const refs = levels.map(({ id }) => ({ provider: "places", scope_type: id, scope_id: id + "1" }));
  const exchanges: unknown[] = [];
  await page.route("**/api/runtime-config", async route => {
    const config = await (await route.fetch()).json();
    config.agentflow.tenantSwitching = true;
    await route.fulfill({ json: config });
  });
  await page.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.split("/api/v1")[1];
    if (path === "/tenants") return route.fulfill({ json: { items: [{ tenant: "factory", role: "member" }], next_cursor: null } });
    if (path === "/scopes") {
      const index = refs.findIndex(ref => ref.scope_id === url.searchParams.get("parent_id")) + 1;
      const item = {
        ref: refs[index], parent_ref: refs[index - 1] ?? null,
        display_name: ["Europe", "France", "Lyon"][index], disabled: index < 2,
      };
      const items = [item];
      if (index === 2) items.push({ ...item, ref: { ...item.ref, scope_id: "other" }, display_name: "Paris", disabled: true });
      return route.fulfill({ json: { levels, items, truncated: false } });
    }
    if (path === "/auth/runtime/exchange") {
      exchanges.push(request.postDataJSON());
      const scopePath = refs.map(ref => ({ provider: ref.provider, scopeType: ref.scope_type, scopeId: ref.scope_id }));
      return route.fulfill({ json: { accessToken: "plant-session", tenant: "factory", scopedContext: { scopePath } } });
    }
    expect(path).toBe("/agents");
    expect(request.headers().authorization).toBe("Bearer plant-session");
    return route.fulfill({ json: [agentWire({ id: "plant-agent", name: "Plant Agent" })] });
  });

  await connect(context, page, "tenant=factory&provider=places&scopeType=area&scopeId=area1");
  await expect(page.getByText(/scope link can’t be verified/)).toBeVisible();
  const open = page.getByRole("button", { name: "Open scoped agents" });
  for (const [label, name] of [["Region", "Europe"], ["Area", "Europe / France"]]) {
    await page.getByRole("combobox", { name: label }).click();
    const option = page.getByRole("option", { name });
    await expect(option).toBeEnabled();
    await expect(option).toHaveAccessibleName(name + " · Browse only");
    await option.click();
    await expect(open).toBeDisabled();
  }
  await page.getByRole("combobox", { name: "Plant" }).click();
  await expect(page.getByRole("option", { name: "France / Paris" })).toBeDisabled();
  await expect(open).toBeDisabled();
  expect(exchanges).toEqual([]);
  await page.getByRole("option", { name: "France / Lyon" }).click();
  await open.click();
  await expect(page.getByText("Plant Agent", { exact: true })).toBeVisible();
  expect(exchanges).toEqual([{ scope: { provider: "places", scopeType: "plant", scopeId: "plant1" } }]);
});
