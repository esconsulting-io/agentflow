import { expect, type Page } from "@playwright/test";

export function experimentsBreadcrumb(page: Page) {
  return page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Experiments", exact: true });
}

export function experimentConfiguration(page: Page) {
  return page.getByRole("button", { name: "Configuration", exact: true });
}

export async function openRunManagement(page: Page) {
  await experimentConfiguration(page).click();
  const drawer = page.getByRole("dialog", { name: "Compare settings", exact: true });
  const disclosure = drawer.locator('acorn-disclosure[label="Manage runs"] details');
  const summary = disclosure.locator("summary");
  await expect(summary).toBeVisible();
  await summary.press("Enter");
  await expect(disclosure).toHaveAttribute("open", "");
  return drawer;
}

export async function addExperimentAgent(page: Page, name: string) {
  await page.getByRole("button", { name: "Add comparison agent", exact: true }).click();
  await page.getByRole("button", { name: "Comparison agent", exact: true }).click();
  await page.getByRole("option", { name, exact: true }).click();
  await page.getByRole("button", { name: "Apply agent", exact: true }).click();
}
