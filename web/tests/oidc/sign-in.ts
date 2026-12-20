import { expect, type Page } from "@playwright/test";

export async function signInWithKeycloak(page: Page, username: "admin" | "member" | "ana" | "sam", path = "/configuration/agents") {
  await page.goto(path);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByLabel("Username or email").fill(username);
  await page.getByLabel("Password", { exact: true }).fill(username);
  await page.getByRole("button", { name: "Sign In", exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === path);
}
