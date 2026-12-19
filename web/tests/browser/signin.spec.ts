import { expect, test } from "@playwright/test";
import { localOrigin } from "./local-origin";

test("local frontend starts the real SDK code flow from the approved sign-in action", async ({ page }) => {
  let authorize: URL | null = null;
  await page.route("https://login.example.invalid/**", async (route) => {
    authorize = new URL(route.request().url());
    await route.fulfill({ contentType: "text/html", body: "<h1>Local hosted-login boundary</h1>" });
  });
  await page.goto("/?view=all#settings");
  const action = page.getByRole("button", { name: "Sign in", exact: true });
  await expect(action).toBeEnabled();
  await expect(page.getByText("Continue with your work account.", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Your account determines which workspace you can access.", { exact: true })).toHaveCount(0);
  const actionWidth = (await action.boundingBox())!.width;
  const contentWidth = (await page.getByTestId("signin-actions").boundingBox())!.width;
  expect(actionWidth).toBeCloseTo(contentWidth);
  await page.screenshot({ path: test.info().outputPath("sign-in-desktop.png") });
  await action.press("Enter");
  await expect(page.getByRole("heading", { name: "Local hosted-login boundary" })).toBeVisible();
  const params = authorize!.searchParams;
  expect(params.get("client_id")).toBe("local-shared-client");
  expect(params.get("audience")).toBe("https://api.example.invalid");
  expect(params.get("response_type")).toBe("code");
  expect(params.get("code_challenge_method")).toBe("S256");
  expect(Boolean(params.get("code_challenge"))).toBe(true);
  expect(Boolean(params.get("state"))).toBe(true);
  expect(params.get("redirect_uri")).toBe(`${localOrigin}/auth/callback`);
  expect(params.get("scope")?.split(" ")).toEqual(expect.arrayContaining(["openid", "profile", "email", "offline_access", "agentflow:admin"]));
  expect(params.has("organization")).toBe(false);
  expect(params.has("tenant")).toBe(false);
});

test("configuration failure is recoverable and does not permit sign-in", async ({ page }) => {
  let requests = 0;
  let finishRetry!: () => void;
  const retryResponse = new Promise<void>((resolve) => { finishRetry = resolve; });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/runtime-config", async (route) => {
    if (++requests === 1) {
      await route.fulfill({ status: 503, body: "unavailable" });
      return;
    }
    await retryResponse;
    await route.continue();
  });
  await page.goto("/");
  await expect(page.getByRole("alert")).toHaveText("We couldn’t load sign-in. Please try again.");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toHaveCount(0);
  const panel = page.getByTestId("signin-entry");
  await expect(panel).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: test.info().outputPath("sign-in-retry-phone.png") });

  const retry = page.getByRole("button", { name: "Try again" });
  await retry.press("Enter");
  const preparing = page.getByRole("button", { name: "Preparing sign-in…" });
  await expect(panel).toBeVisible();
  await expect(preparing).toBeDisabled();
  await preparing.press("Enter");
  finishRetry();
  const signIn = page.getByRole("button", { name: "Sign in", exact: true });
  await expect(signIn).toBeEnabled();
  await expect(signIn).toBeFocused();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(requests).toBe(2);
});

test("preview configuration cannot start a live sign-in even with a configured client", async ({ page }) => {
  await page.route("**/api/runtime-config", async (route) => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto("/");
  await expect(page.getByRole("alert")).toHaveText("Sign-in is unavailable. Contact your administrator.");
  await expect(page.getByRole("button")).toHaveCount(0);
});
