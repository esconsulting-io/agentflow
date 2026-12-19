import { expect } from "@playwright/test";
import { test } from "./safety.ts";
import { approvedCallback } from "./prerequisites.ts";
import { openCallbackEntry } from "./callback-entry.ts";

test.use({ headless: false });
test("e2e/auth.callback.success", async ({ browser }) => {
  test.setTimeout(300_000);
  const approved = approvedCallback(process.env);
  let phase = "runtime";
  for (const destination of ["/", "/?view=all#settings"]) {
    phase = "runtime";
    const context = await browser.newContext({ storageState: { cookies: [], origins: [] }, serviceWorkers: "block", acceptDownloads: false });
    context.setDefaultTimeout(10_000);
    context.setDefaultNavigationTimeout(15_000);
    try {
      const entry = await openCallbackEntry(context, approved, destination);
      const { page } = entry;
      expect(entry.requestedProtectedAPI()).toBe(false);
      phase = "hosted-login";
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.waitForURL((url) => url.origin === `https://${approved.domain}` &&
        (url.pathname === approved.loginPath || url.pathname.startsWith(`${approved.loginPath}/`)), { timeout: 15_000 });
      await page.locator(approved.loginSelector).first().waitFor({ state: "visible", timeout: 15_000 });
      phase = "callback";
      const heading = page.getByRole("heading", { name: "You're signed in", exact: true });
      await heading.waitFor({ state: "visible", timeout: 120_000 });
      expect(page.url() === `${approved.baseURL}${destination}` && entry.acceptedTokenResponse() && !entry.requestedProtectedAPI()).toBe(true);
      await expect(heading).toBeFocused();
      await expect(page.locator("main button, main a, main input, main select")).toHaveCount(0);
    } catch {
      throw new Error(`Connected callback failed: ${phase}.`);
    } finally {
      await context.close();
    }
  }
});
