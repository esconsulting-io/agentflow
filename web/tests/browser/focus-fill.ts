import { expect, type Locator } from '@playwright/test';

export async function expectFocusFill(control: Locator, outline: 'none' | 'solid' = 'none') {
  await expect(control).toBeFocused();
  await expect(control).toHaveCSS('outline-style', outline);
  if (outline === 'solid') await expect(control).toHaveCSS('outline-width', '2px');
  await expect(control).toHaveCSS('text-decoration-line', 'none');
  await expect.poll(() => control.evaluate(node => {
    const style = getComputedStyle(node);
    return style.backgroundImage !== 'none' || style.backgroundColor !== 'rgba(0, 0, 0, 0)';
  })).toBe(true);
}
