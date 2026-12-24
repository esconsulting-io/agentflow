import { expect, test } from "@playwright/test";
import type { ScopeOption } from "../../src/lib/responses/resources/admin_scopes.ts";
import { authorizedPath, productId } from "../fixtures/sdk-agents-api";
import { grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";

test("the Agents catalog keeps scope management in the main navigation on desktop and mobile", async ({ page, context }) => {
  const tenant = "sdk-tenant";
  grantAccessToken(context, { scope: "agentflow:admin", "https://tokens.example.invalid/tenant": tenant });
  await connect(context, page);

  const scopeSwitcher = page.getByRole("button", { name: /^Switch scope\. Current:/ }).filter({ visible: true });
  const manageScopes = page.getByRole("button", { name: "Manage scopes", exact: true });
  const header = page.locator(".agents-page-header");
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "New agent", exact: true })).toBeVisible();
  await expect(header.getByText(tenant, { exact: true })).toHaveCount(0);
  await expect(scopeSwitcher).toHaveAccessibleName(/Tenant level$/);

  for (const width of [1416, 390]) {
    await page.setViewportSize({ width, height: 846 });
    await expect(manageScopes).toHaveCount(0);
    if (width === 390) await page.getByRole("button", { name: "Open navigation", exact: true }).click();
    await scopeSwitcher.click();
    await manageScopes.click();
    await expect(page).toHaveURL(/\/configuration\/scopes$/);
    await expect(page.getByRole("heading", { name: "Scopes", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Back to agents", exact: true }).click();
    await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  }
});

for (const screen of ["Agents catalog", "agent detail"]) {
  test(`mobile navigation identifies the active tenant from the ${screen}`, async ({ page, context }) => {
    const tenant = "northwind_research";
    const otherTenant = "northwind_operations";
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/runtime-config", async route => {
      const config = await (await route.fetch()).json();
      await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
    });
    await page.route("**/api/agentflow/api/v1/standalone/access/tenants", route => route.fulfill({
      json: [{ tenant, role: "admin" }, { tenant: otherTenant, role: "admin" }],
    }));
    await connect(context, page);
    await page.getByRole("combobox", { name: "Tenant", exact: true }).click();
    await page.getByRole("option", { name: `${tenant} · Admin`, exact: true }).click();
    await page.getByRole("button", { name: "Open tenant", exact: true }).click();

    const agent = page.getByRole("link", { name: "SDK Specialist", exact: true });
    await expect(agent).toBeVisible();
    if (screen === "agent detail") {
      await agent.click();
      await expect(page.getByRole("heading", { name: "Agent Settings", exact: true })).toBeVisible();
    }

    await page.getByRole("button", { name: "Open navigation", exact: true }).click();
    const drawer = page.getByRole("dialog", { name: screen === "Agents catalog" ? "AgentFlow" : "SDK Specialist", exact: true });
    const scope = drawer.getByRole("group", { name: "Workspace scope", exact: true });
    await expect(scope.getByText(tenant, { exact: true })).toBeVisible();
    await expect(scope.getByText(otherTenant, { exact: true })).toHaveCount(0);
    await expect(scope.getByRole("button", { name: "Switch scope. Current: Tenant level", exact: true })).toBeVisible();
  });
}

test("a tenant admin provisions the first scope hierarchy and manages direct user access", async ({ page, context }) => {
  const tenant = "fabrikam";
  const otherTenant = "another_dev_tenant";
  const subject = "auth0|scope-member";
  const divisionId = "90000000-0000-4000-8000-000000000011";
  const teamId = "90000000-0000-4000-8000-000000000012";
  const records: ScopeOption[] = [];
  const writes: string[] = [];
  let assigned = false;

  await page.route("**/api/runtime-config", async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
  });
  await page.route("**/api/agentflow/api/v1/standalone/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname.endsWith("/access/tenants")) {
      return route.fulfill({ json: [{ tenant, role: "admin" }, { tenant: otherTenant, role: "admin" }] });
    }
    expect(request.headers()["x-agentflow-tenant"]).toBe(tenant);
    expect(request.headers()["authorization"]).toBe("Bearer local-fixture-access-token");
    if (url.pathname.endsWith("/scope-grants")) {
      const grant = { subject, scope_type: "team", scope_id: teamId };
      if (request.method() === "GET") {
        expect(url.searchParams.get("subject")).toBe(subject);
        const divisionGrant = { subject, scope_type: "division", scope_id: divisionId };
        return route.fulfill({ json: assigned ? [divisionGrant, grant] : [divisionGrant] });
      }
      expect(request.postDataJSON()).toEqual(grant);
      writes.push(request.method());
      assigned = request.method() === "PUT";
      return route.fulfill({ status: 204 });
    }
    expect(request.method()).toBe("POST");
    const { display_name, level_id = "product", product_id, parent_id } = request.postDataJSON();
    const id = level_id === "product" ? productId : level_id === "division" ? divisionId : teamId;
    if (level_id !== "product") {
      expect(product_id).toBe(productId);
      expect(parent_id).toBe(level_id === "division" ? null : divisionId);
    }
    const parent = records.at(-1);
    const ref = { provider: "standalone", scope_type: level_id, scope_id: id };
    records.push({
      ...authorizedPath.segments[0], id, value: id, ref, label: display_name, display_name,
      level_id, parent_level_id: parent?.level_id ?? null, parent_value: parent?.value ?? null,
      parent_ref: parent?.ref ?? null,
    });
    writes.push(level_id);
    return route.fulfill({ status: 201, json: { id } });
  });
  const { api, auth } = await connect(context, page, "", fixture => {
    const product = fixture.scopeProviders[0].levels[0];
    fixture.scopeProviders[0].levels.push(
      { ...product, id: "division", label: "Divisions", parent_level_id: "product" },
      { ...product, id: "team", label: "Teams", parent_level_id: "division" },
    );
    fixture.scopeOptions.length = 0;
    fixture.setBeforeRequest(async call => {
      if (call.path === "/api/v1/admin/scopes/options") {
        const selectedTenant = call.headers.get("x-agentflow-tenant");
        expect([tenant, otherTenant]).toContain(selectedTenant);
        fixture.scopeOptions.splice(0, fixture.scopeOptions.length, ...(selectedTenant === tenant ? records : []));
      }
    });
  }, "/configuration/scopes");
  await expect(page.getByRole("heading", { name: "Choose your tenant" })).toBeVisible();
  await page.getByRole("combobox", { name: "Tenant", exact: true }).click();
  await page.getByRole("option", { name: "fabrikam · Admin" }).click();
  await page.getByRole("button", { name: "Open tenant" }).click();
  await expect(page.getByRole("heading", { name: "Scopes", exact: true })).toBeVisible();
  await expect(page.getByText(tenant, { exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Division name" })).toHaveCount(0);

  for (const [kind, name] of [["Product", "Operations"], ["Division", "Delivery"], ["Team", "Support"]]) {
    const title = `Add ${kind.toLowerCase()}`;
    const launcher = page.getByRole("button", { name: title, exact: true });
    await launcher.click();
    const dialog = page.getByRole("dialog", { name: title, exact: true });
    await dialog.getByRole("textbox", { name: `${kind} name` }).fill(name);
    await dialog.getByRole("button", { name: `Create ${kind.toLowerCase()}` }).click();
    await expect(page.getByRole("status")).toContainText(`${kind} created.`);
    await expect(launcher).toBeFocused();
    await page.getByRole("combobox", { name: kind, exact: true }).click();
    await page.getByRole("option", { name, exact: true }).click();
  }
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await expect(page.getByRole("heading", { name: "Access to Support" })).toBeVisible();
  await page.getByRole("textbox", { name: "Auth0 user ID" }).fill(subject);
  await page.getByRole("button", { name: "Check access" }).click();
  await expect(page.getByText("No direct assignment.", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Grant access", exact: true }).click();
  await expect(page.getByRole("button", { name: "Revoke access", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Check access" }).click();
  await page.getByRole("button", { name: "Revoke access", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("Direct access revoked.");
  await expect(page.getByText("Access is inherited from Delivery.", { exact: false })).toBeVisible();
  expect(assigned).toBe(false);
  expect(writes).toEqual(["product", "division", "team", "PUT", "DELETE"]);

  await page.getByRole("button", { name: "Back to agents" }).click();
  await expect(page.getByRole("button", { name: "Manage scopes" })).toBeVisible();
  expect(api.calls.some(call => call.path === "/api/v1/agents")).toBe(false);
  await page.getByRole("button", { name: "Manage scopes" }).click();
  await expect(page.getByRole("combobox", { name: "Product", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Change tenant", exact: true }).click();
  await page.getByRole("combobox", { name: "Tenant", exact: true }).click();
  await page.getByRole("option", { name: "another_dev_tenant · Admin" }).click();
  await page.getByRole("button", { name: "Open tenant" }).click();
  await page.getByRole("button", { name: "Manage scopes" }).click();
  await page.getByRole("button", { name: "Add product" }).click();
  await expect(page.getByRole("dialog", { name: "Add product" }).getByRole("textbox", { name: "Product name" })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Product", exact: true })).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Auth0 user ID" })).toHaveCount(0);
  expect(auth.tokenRequests()).toBe(1);
});

test("scope creation retains rejected input and verifies a lost acknowledgement without replay", async ({ page, context }) => {
  let writes = 0;
  let acceptedName = "";
  await page.route("**/api/agentflow/api/v1/standalone/products", async route => {
    writes++;
    expect(route.request().method()).toBe("POST");
    if (writes === 1) return route.fulfill({ status: 422, json: { detail: "Invalid name" } });
    acceptedName = route.request().postDataJSON().display_name;
    return route.abort("connectionreset");
  });
  const { api } = await connect(context, page, "", fixture => {
    const product = fixture.scopeProviders[0].levels[0];
    fixture.scopeProviders[0].levels.push(
      { ...product, id: "division", label: "Divisions", parent_level_id: "product" },
      { ...product, id: "team", label: "Teams", parent_level_id: "division" },
    );
    fixture.scopeOptions.length = 0;
    fixture.setBeforeRequest(async call => {
      if (call.path !== "/api/v1/admin/scopes/options" || !acceptedName) return;
      const option = authorizedPath.segments[0];
      fixture.scopeOptions.splice(0, fixture.scopeOptions.length, { ...option, display_name: acceptedName, label: acceptedName });
    });
  }, "/configuration/scopes");

  const launcher = page.getByRole("button", { name: "Add product", exact: true });
  const dialog = page.getByRole("dialog", { name: "Add product", exact: true });
  const name = dialog.getByRole("textbox", { name: "Product name (required)", exact: true });
  const submit = dialog.getByRole("button", { name: "Create product", exact: true });
  await launcher.click();
  await name.fill("Operations");
  await submit.click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(name).toHaveValue("Operations");
  await expect(name).toBeEditable();

  await name.fill("Field operations");
  await submit.click();
  await expect(dialog.getByRole("button", { name: "Check saved scopes", exact: true })).toBeVisible();
  await expect(submit).toBeDisabled();
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(launcher).toBeFocused();

  await launcher.click();
  await expect(name).toHaveValue("Field operations");
  await expect(submit).toBeDisabled();
  const check = dialog.getByRole("button", { name: "Check saved scopes", exact: true });
  const read = "GET /api/v1/admin/scopes/options";
  api.failures.set(read, 403);
  await check.click();
  await expect(dialog.getByRole("alert")).toContainText("Couldn’t check saved scopes");
  await expect(submit).toBeDisabled();
  expect(writes).toBe(2);

  api.failures.delete(read);
  await check.click();
  await expect(dialog).toHaveCount(0);
  await expect(launcher).toBeFocused();
  await expect(page.getByRole("status")).toContainText("Product created.");
  await page.getByRole("combobox", { name: "Product", exact: true }).click();
  await expect(page.getByRole("option", { name: "Field operations", exact: true })).toBeVisible();
  expect(writes).toBe(2);
});

test("a denied scope directory cannot expose mutation controls", async ({ page, context }) => {
  await connect(context, page, "", api => {
    api.failures.set("GET /api/v1/admin/scopes/providers", 403);
  }, "/configuration/scopes");
  await expect(page.getByRole("alert")).toContainText("You need tenant admin access");
  await expect(page.getByRole("button", { name: "Add product" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Grant access" })).toHaveCount(0);
});

test("management uses level permissions, checks uncertain writes and displays only reported inheritance", async ({ page, context }) => {
  const parent = { provider: "standalone", scope_type: "region", scope_id: productId };
  const leaf = { provider: "standalone", scope_type: "plant", scope_id: "lyon" };
  const path = [parent, leaf];
  let writes = 0, reads = 0;
  await page.route("**/api/v1/admin/scopes/management**", async route => {
    const request = route.request();
    if (request.method() === "GET") return route.fulfill({ json: {
      provider_id: parent.provider, operations: ["create", "rename", "list_grants", "grant", "revoke"],
      by_level: {region: ["create", "rename"], plant: ["list_grants", "grant", "revoke"]},
    }});
    const body = request.postDataJSON();
    if (request.url().endsWith("/rename")) {
      expect(body).toEqual({ path:[parent], name:"New region", revision:7 });
      return route.fulfill({ status:409, json:{code:"scope_management_conflict"} });
    }
    expect(body).toEqual({path, subject:"ana"});
    if (request.url().endsWith("/list")) {
      reads++;
      return route.fulfill({json:{...body, tenant_name:"northwind", direct:reads>1,
        inherited_from:reads>1 ? [parent] : [], truncated:reads>1}});
    }
    expect(request.url()).toContain("/grants/grant");
    writes++;
    const [status,code] = [[403,"scope_management_denied"],[503,"scope_write_not_started"],[502,"scope_write_unconfirmed"]][writes-1];
    return route.fulfill({status:Number(status),json:{code,details:{operation_id:"op-12"}}});
  });
  await connect(context,page,"",api=>{
    const level=api.scopeProviders[0].levels[0];
    api.scopeProviders[0].levels=[
      {...level,id:"region",label:"Region",can_create:true,can_grant:false},
      {...level,id:"plant",label:"Plant",parent_level_id:"region",can_create:false,can_grant:true},
    ];
    const root={...api.scopeOptions[0],ref:parent,level_id:"region",label:"Europe",display_name:"Europe",metadata:{revision:7}};
    api.scopeOptions.splice(0,1,root,{...root,id:"lyon",value:"lyon",ref:leaf,level_id:"plant",label:"Lyon",
      display_name:"Lyon",parent_ref:parent,parent_value:root.value,parent_level_id:"region"});
  },"/configuration/scopes");
  const button=(name:string)=>page.getByRole("button",{name,exact:true});
  await page.getByRole("combobox",{name:"Region"}).click();
  await page.getByRole("option",{name:"Europe"}).click();
  await expect(button("Add plant")).toHaveCount(0);
  await button("Rename region").click();
  const dialog=page.getByRole("dialog");
  await dialog.getByRole("textbox").fill("New region");
  await dialog.getByRole("button",{name:"Rename region"}).click();
  await expect(dialog.getByRole("alert")).toContainText("scope changed");
  await button("Check saved scopes").click();
  await page.getByRole("combobox",{name:"Plant"}).click();
  await page.getByRole("option",{name:"Lyon"}).click();
  await page.getByRole("textbox",{name:"Sign-in ID"}).fill("ana");
  await button("Check access").click();
  await expect(page.getByText("No inherited access.")).toBeVisible();
  for(const message of ["refused","not started","op-12"]){
    await button("Grant access").click();
    await expect(page.getByRole("alert")).toContainText(message);
  }
  await expect(button("Grant access")).toHaveCount(0);
  await button("Check access").click();
  await expect(button("Revoke access")).toBeVisible();
  await expect(page.getByText("Access is inherited from Europe.")).toBeVisible();
  await expect(page.getByText("Only some inherited assignments are shown.")).toBeVisible();
  expect([reads,writes]).toEqual([2,3]);
});

for (const status of [200, 403, 503]) {
  test(`legacy management on a current Core requires an empty declaration, HTTP ${status}`, async ({ page, context }) => {
    const writes: string[] = [];
    await page.route("**/api/v1/admin/scopes/management?*", route => route.fulfill({
      status, json: { provider_id: "standalone", operations: [], by_level: {} },
    }));
    await page.route("**/api/v1/standalone/**", route => {
      writes.push(route.request().method());
      return route.fulfill({ json: {} });
    });
    await connect(context, page, "", api => {
      const root = api.scopeProviders[0].levels[0];
      api.scopeProviders[0].levels.push(
        { ...root, id: "division", label: "Divisions", parent_level_id: "product" },
        { ...root, id: "team", label: "Teams", parent_level_id: "division" },
      );
    }, "/configuration/scopes");
    const add = page.getByRole("button", { name: "Add product" });
    if (status === 200) await expect(add).toBeVisible();
    else {
      await expect(page.getByRole("alert")).toBeVisible();
      await expect(add).toHaveCount(0);
    }
    expect(writes).toEqual([]);
  });
}
