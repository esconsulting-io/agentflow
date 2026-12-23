import { expect, type Locator, type Page } from '@playwright/test';

export function availabilityButton(root: Page | Locator, name: string) {
  return root.getByRole('button', { name: name + ' availability,' });
}

export function availabilityEditor(page: Page) {
  return page.getByRole('dialog', { name: / availability$/ });
}

export async function saveAvailability(page: Page) {
  const editor = availabilityEditor(page);
  await editor.getByRole('switch').click();
  await editor.getByRole('button', { name: 'Save', exact: true }).click();
}

export async function changeAvailability(trigger: Locator) {
  await trigger.click();
  await saveAvailability(trigger.page());
}

export async function resetAvailability(trigger: Locator) {
  await trigger.click();
  const editor = availabilityEditor(trigger.page());
  await editor.getByRole('radio', { name: /Use inherited setting/ }).check();
  await editor.getByRole('button', { name: /^Reset/ }).click();
}

export async function expectAvailability(trigger: Locator, on: boolean) {
  await expect(trigger).toHaveAccessibleName(on ? / availability, On$/ : / availability, Off$/);
}
