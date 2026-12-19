import { startupStatus } from "./startup-status";
import { expect } from "@playwright/test";
import { test } from "../e2e/safety.ts";
import { callbackFixture, localAuthApproval } from "./auth0-fixture.ts";
import { openCallbackEntry } from "../e2e/callback-entry.ts";

for (const destination of ["/", "/?view=all#settings"]) {
  test(`local callback completes the real SDK flow and returns to ${destination}`, async ({ context }) => {
    const fixture = await callbackFixture(context);
    const entry = await openCallbackEntry(context, localAuthApproval, destination);
    const { page } = entry;
    expect(entry.requestedProtectedAPI()).toBe(false);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await fixture.tokenRequested;
    await expect(startupStatus(page)).toBeVisible();
    expect(page.url() === `${localAuthApproval.baseURL}/`).toBe(true);
    await expect(page.getByRole("button", { name: "Sign in", exact: true })).toHaveCount(0);
    fixture.release();
    await expect(page.getByRole("heading", { name: "You're signed in", exact: true })).toBeFocused();
    expect(page.url() === `${localAuthApproval.baseURL}${destination}`).toBe(true);
    await expect(page.getByText("Your workspace access still needs to be confirmed.", { exact: true })).toBeVisible();
    await expect(page.locator("main button, main a, main input, main select")).toHaveCount(0);
    expect(fixture.tokenRequests() === 1 && entry.acceptedTokenResponse() && !entry.requestedProtectedAPI()).toBe(true);
  });
}

test("SDK nonce rejection returns to sign-in without exposing provider diagnostics", async ({ page, context }) => {
  const fixture = await callbackFixture(context, true);
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await fixture.tokenRequested;
  fixture.release();
  await expect(page.getByRole("alert")).toHaveText("Sign-in could not be completed. Please sign in again.");
  await expect(page.getByRole("heading", { name: "You're signed in", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();
  expect(page.url() === `${localAuthApproval.baseURL}/`).toBe(true);
  expect((await page.locator("body").innerText()).includes("nonce")).toBe(false);
});

test("missing transactions and legacy callbacks fail closed with clean URLs", async ({ page }) => {
  for (const response of ["?code=local-code&state=local-state", "#access_token=local-legacy-value", ""]) {
    await page.goto(`/auth/callback${response}`);
    await expect(page.getByRole("alert")).toHaveText("Sign-in could not be completed. Please sign in again.");
    await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();
    await expect(page.getByTestId("callback-card")).toHaveCount(0);
    expect(page.url() === `${localAuthApproval.baseURL}/`).toBe(true);
  }
});

test("callback response is removed even when runtime configuration is unavailable", async ({ page }) => {
  await page.route("**/api/runtime-config", (route) => route.fulfill({ status: 503, body: "unavailable" }));
  await page.goto("/auth/callback?code=local-code&state=local-state");
  await expect(page.getByRole("alert")).toHaveText("We couldn’t load sign-in. Please try again.");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Try again", exact: true })).toBeEnabled();
  expect(page.url() === `${localAuthApproval.baseURL}/`).toBe(true);
});

test("application query keys on the root route are preserved without callback processing", async ({ page }) => {
  const destination = "/?code=application-value&state=application-state#settings";
  await page.goto(destination);
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();
  await expect(page.getByTestId("callback-card")).toHaveCount(0);
  expect(page.url() === `${localAuthApproval.baseURL}${destination}`).toBe(true);
});
