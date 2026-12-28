import { expect, type Locator, type Page } from "@playwright/test";

export async function addFirstManualQuestion(page: Page, question: string, expectedAnswer: string) {
  await page.getByText("Add manually", { exact: true }).click();
  await page.getByRole("button", { name: "Add first question", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Add question", exact: true });
  await dialog.getByRole("textbox", { name: "Question (required)", exact: true }).fill(question);
  await dialog.getByRole("textbox", { name: "Expected answer (required)", exact: true }).fill(expectedAnswer);
  await dialog.getByRole("button", { name: "Add question", exact: true }).click();
  await expect(dialog).toBeHidden();
}

export function setActionTrigger(header: Locator) {
  return header.getByRole("button", { name: "More actions", exact: true });
}

export async function chooseSetAction(header: Locator, action: string) {
  await setActionTrigger(header).click();
  await header.getByRole("menuitem", { name: action, exact: true }).click();
}

export async function expectSetActionDisabled(header: Locator, action: string) {
  await expect(setActionTrigger(header)).toHaveAccessibleDescription(/\S/);
  await setActionTrigger(header).click();
  const item = header.getByRole("menuitem", { name: action, exact: true });
  await expect(item).toBeDisabled();
  await header.page().keyboard.press("Escape");
  await expect(item).toBeHidden();
}
