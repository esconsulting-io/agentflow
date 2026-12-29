import { expect, type Locator, type Page } from '@playwright/test';

export async function keyboardFocus(page: Page, target: Locator) {
  await page.mouse.move(0, 0);
  await page.keyboard.press('Tab');
  await target.focus();
  await expect(target.and(page.locator(':focus-visible'))).toBeFocused();
}

export async function expectRowHighlight(page: Page, link: Locator, focusFill: 'match-hover' | 'lighter-than-hover' = 'match-hover') {
  const row = link.locator('xpath=ancestor::tr[1]');
  const cell = row.getByRole('cell').first();
  const background = (element: Element) => getComputedStyle(element).backgroundColor;
  await expect(link).toBeVisible();
  const idle = await cell.evaluate(background);
  await cell.hover();
  const highlight = await cell.evaluate(background);
  expect(highlight).not.toBe(idle);

  const cells = row.getByRole('cell').or(row.getByRole('rowheader'));
  for (const rowCell of await cells.all()) await expect(rowCell).toHaveCSS('background-color', highlight);

  await keyboardFocus(page, link);
  await expect(link).toHaveCSS('outline-style', 'none');
  const focusedHighlight = await cell.evaluate(background);
  if (focusFill === 'lighter-than-hover') {
    const [hoverLightness, focusLightness] = await cell.evaluate((element, colors) => {
      const canvas = element.ownerDocument.createElement('canvas');
      canvas.width = 1;
      canvas.height = 1;
      const context = canvas.getContext('2d')!;
      return colors.map(color => {
        context.fillStyle = color;
        context.fillRect(0, 0, 1, 1);
        const [red, green, blue] = context.getImageData(0, 0, 1, 1).data;
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
      });
    }, [highlight, focusedHighlight]);
    expect(focusLightness).toBeGreaterThan(hoverLightness);
  } else {
    expect(focusedHighlight).toBe(highlight);
  }
  for (const rowCell of await cells.all()) await expect(rowCell).toHaveCSS('background-color', focusedHighlight);
  if (await row.getAttribute('tabindex') === '0') {
    await keyboardFocus(page, row);
    await expect(row).toHaveCSS('outline-style', 'none');
    const rowFill = await cell.evaluate(background);
    expect(rowFill).not.toBe(idle);
    for (const rowCell of await cells.all()) await expect(rowCell).toHaveCSS('background-color', rowFill);
  }
}
