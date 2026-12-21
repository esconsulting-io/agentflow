import { expect, type Locator } from '@playwright/test';

export function drawerActionTrigger(drawer: Locator) {
  return drawer.getByRole('button', { name: 'More actions', exact: true });
}

export async function openDrawerAction(drawer: Locator, label: string) {
  await drawerActionTrigger(drawer).click();
  return drawer.getByRole('menuitem', { name: label, exact: true });
}

export async function chooseDrawerAction(drawer: Locator, label: string) {
  await (await openDrawerAction(drawer, label)).click();
}

export async function expectDrawerActionEnabled(drawer: Locator, label: string, enabled: boolean) {
  if (!enabled) await expect(drawerActionTrigger(drawer)).toHaveAccessibleDescription(/\S/);
  const item = await openDrawerAction(drawer, label);
  if (enabled) await expect(item).toBeEnabled();
  else await expect(item).toBeDisabled();
  await drawer.page().keyboard.press('Escape');
  await expect(item).toBeHidden();
}

function slideState(close: Element) {
  const sliding = '[data-acorn-drawer-content], [data-workspace-drawer-entry], .agents-workspace-companion';
  let state = 'outside a sliding surface';
  for (let node: Element | null = close; node; node = node.parentElement ?? (node.getRootNode() as ShadowRoot).host ?? null) {
    if (!node.matches(sliding)) continue;
    if (getComputedStyle(node).transform !== 'none') return 'sliding';
    state = 'settled';
  }
  return state;
}

export async function clickSettledClose(close: Locator) {
  await expect.poll(() => close.evaluate(slideState)).toBe('settled');
  await close.click();
}
