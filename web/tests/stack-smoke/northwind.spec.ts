import { expect, test } from "@playwright/test";
import { signInWithKeycloak } from "../oidc/sign-in.ts";

test("Ana opens Lyon through Europe and cannot enter Austin", async ({ page, request }) => {
  await signInWithKeycloak(page, "ana");
  const open = page.getByRole("button", { name: "Open scoped agents" });
  async function choose(label: string, name: string) {
    await page.getByRole("combobox", { name: label, exact: true }).click();
    const option = page.getByRole("option", { name, exact: true });
    await expect(option).toBeVisible();
    await expect(page.getByRole("option", { name: /Austin|Americas/ })).toHaveCount(0);
    await option.click();
  }

  await expect(page.getByRole("combobox", { name: "Region" })).toBeVisible();
  await page.goto("/configuration/agents?provider=northwind&scopeType=plant&scopeId=austin");
  await expect(page.getByRole("alert")).toContainText("This scope link can’t be verified");
  await expect(open).toBeDisabled();
  await expect(page.getByRole("heading", { name: /^Agents in / })).toHaveCount(0);

  await choose("Region", "Europe");
  await expect(page.getByRole("combobox", { name: "Plant" })).toBeVisible();
  await expect(open).toBeDisabled();
  await choose("Plant", "Europe / Lyon");
  const exchange = page.waitForResponse("**/api/v1/auth/runtime/exchange");
  const listed = page.waitForResponse("**/api/v1/agents");
  await open.click();
  const entered = await exchange;
  expect(entered.status()).toBe(200);
  const session = await entered.json();
  expect(session.scopedContext.scopePath).toMatchObject([
    { provider: "northwind", scopeType: "region", scopeId: "europe" },
    { provider: "northwind", scopeType: "plant", scopeId: "lyon" },
  ]);
  const response = await listed;
  expect(response.status(), response.ok() ? "" : (await response.json()).code).toBe(200);
  const bearer = (await response.request().allHeaders()).authorization;
  expect(bearer === `Bearer ${session.accessToken}`, "agents listed with the Lyon session").toBe(true);
  const agents = page.getByRole("region", { name: "Agents in Lyon" });
  await expect(agents.getByText("AI Agent", { exact: true })).toBeVisible();

  const authorization = (await entered.request().allHeaders()).authorization!;
  const denied = await request.post(entered.url(), {
    headers: { authorization },
    data: { scope: { provider: "northwind", scopeType: "plant", scopeId: "austin" } },
  });
  expect(denied.status()).toBe(401);
  expect((await denied.json()).code).toBe("runtime_authority_invalid");
});

test("Sam can browse through the Americas to Austin but cannot enter the region", async ({ page, request }) => {
  await signInWithKeycloak(page, "sam");
  await page.getByRole("combobox", { name: "Region" }).click();
  await page.getByRole("option", { name: "Americas · Browse only", exact: true }).click();
  const open = page.getByRole("button", { name: "Open scoped agents" });
  await expect(open).toBeDisabled();
  await page.getByRole("combobox", { name: "Plant" }).click();
  await page.getByRole("option", { name: "Americas / Austin", exact: true }).click();

  const exchange = page.waitForResponse("**/api/v1/auth/runtime/exchange");
  await open.click();
  const entered = await exchange;
  expect(entered.status()).toBe(200);
  await expect(page.getByRole("region", { name: "Agents in Austin" }).getByText("AI Agent", { exact: true })).toBeVisible();

  const authorization = (await entered.request().allHeaders()).authorization!;
  const denied = await request.post(entered.url(), {
    headers: { authorization },
    data: { scope: { provider: "northwind", scopeType: "region", scopeId: "americas" } },
  });
  expect(denied.status()).toBe(400);
  expect((await denied.json()).code).toBe("runtime_session_path_invalid");
});
