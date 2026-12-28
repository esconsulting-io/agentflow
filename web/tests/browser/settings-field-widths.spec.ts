import type { Locator } from '@playwright/test';
import { agentModelPicker, connect, expect, openSpecialist, specialistId, test } from './agent-create-edit/helpers';
import { enterAgentEdit } from './agent-edit-actions';
import { editGuardrail, guardrailPanel, installGuardrails, openGuardrail, openGuardrails } from './guardrails-fixture';
import { chooseKeyMode, installModelAccess, keyMode, openModels } from './model-access-fixture';
import { setCreationModels, type WireModel } from '../fixtures/sdk/create';
import { runtimeModel } from '../fixtures/sdk/config';

test.use({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });

async function expectWidth(control: Locator, width: number | 'field', fieldFraction = 1) {
  await expect(control).toBeVisible();
  await expect.poll(() => control.evaluate((node, { expected, fieldFraction }) => {
    const field = node.closest('acorn-form-field');
    if (!field) throw new Error('Expected an Acorn field around the settings control');
    const available = field.getBoundingClientRect().width * fieldFraction;
    const target = expected === 'field' ? available : Math.min(expected, available);
    return Math.abs(node.getBoundingClientRect().width - target);
  }, { expected: width, fieldFraction })).toBeLessThan(1);
}

async function expectPlacement(control: Locator, placement: 'horizontal' | 'stacked') {
  await expect(control).toBeVisible();
  await expect.poll(() => control.evaluate(node => {
    const label = node.closest('acorn-form-field')?.shadowRoot?.querySelector('.identity');
    if (!label) throw new Error('Expected a visible label region for the settings control');
    const labelBox = label.getBoundingClientRect();
    const controlBox = node.getBoundingClientRect();
    if (labelBox.bottom <= controlBox.top + 1) return 'stacked';
    if (labelBox.right <= controlBox.left + 1) return 'horizontal';
    return 'overlapping';
  })).toBe(placement);
}

test('horizontal settings fields switch at the 480px container breakpoint', async ({ page }) => {
  await page.goto('/tests/browser/probes/settings-field-widths.html');
  const form = page.getByRole('form', { name: 'Settings width examples' });
  const shortCode = form.getByLabel('Short code', { exact: true });
  const richText = form.locator('acorn-rich-text-editor');

  await form.evaluate(node => { node.style.inlineSize = '479px'; });
  await expectPlacement(shortCode, 'stacked');

  await form.evaluate(node => { node.style.inlineSize = '480px'; });
  await expectPlacement(shortCode, 'horizontal');
  await expectPlacement(richText, 'stacked');
});

test('Agent Settings uses standard widths for generated and composed controls', async ({ context, page }) => {
  await connect(context, page, undefined, api => {
    setCreationModels(api.state, [runtimeModel('model-ready', {
      name: 'Ready model', efforts: ['low', 'medium', 'high'], sampling: ['temperature'],
    }) as WireModel]);
    Object.assign(api.configs[specialistId].llm_config, { model: 'model-ready', temperature: 0.35 });
  });
  await openSpecialist(page);
  await enterAgentEdit(page);

  const main = page.getByRole('main');
  await expectWidth(main.getByRole('textbox', { name: 'Name (required)', exact: true }), 384);
  const modelRow = main.getByRole('group', { name: 'Model and reasoning', exact: true });
  const model = agentModelPicker(page);
  await expect(model).toBeVisible();
  await expect.poll(async () => {
    const [row, control] = await Promise.all([modelRow.boundingBox(), model.boundingBox()]);
    return row && control ? Math.abs(row.x + row.width - control.x - control.width) : Infinity;
  }).toBeLessThan(1);
  await expectWidth(main.getByRole('textbox', { name: 'Temperature', exact: true }), 128);
  await expectWidth(main.getByRole('textbox', { name: 'Description', exact: true }), 'field');
});

test('Guardrail view and edit keep Failure message full-width across viewport sizes', async ({ page }) => {
  await installGuardrails(page);
  await openGuardrails(page);
  await openGuardrail(page, 'Maximum response length');

  const drawer = guardrailPanel(page);
  let message = drawer.getByRole('textbox', { name: 'Failure message', exact: true });
  await expect(message).not.toBeEditable();
  await expectPlacement(message, 'stacked');
  await expectWidth(message, 'field');

  await page.setViewportSize({ width: 390, height: 844 });
  await expectPlacement(message, 'stacked');
  await expectWidth(message, 'field');

  await page.setViewportSize({ width: 1440, height: 900 });
  await editGuardrail(page);
  message = drawer.getByRole('textbox', { name: 'Failure message (required)', exact: true });
  await expect(message).toBeEditable();
  const cadence = drawer.getByRole('combobox', { name: 'Cadence', exact: true }).and(page.locator('button'));
  const limit = drawer.getByRole('spinbutton', { name: 'Maximum characters (required)', exact: true });
  const reset = drawer.getByRole('button', { name: 'Reset to default', exact: true });
  const expectResetGap = () => expect.poll(async () => {
    const [fieldBox, resetBox] = await Promise.all([message.boundingBox(), reset.boundingBox()]);
    return fieldBox && resetBox ? resetBox.y - fieldBox.y - fieldBox.height : null;
  }).toBeGreaterThanOrEqual(8);

  await expectPlacement(cadence, 'horizontal');
  await expectPlacement(limit, 'horizontal');
  await expectPlacement(message, 'stacked');
  await expectWidth(cadence, 384, 0.4);
  await expectResetGap();
  await cadence.click();
  await page.getByRole('option', { name: 'First message', exact: true }).click();
  await expect(cadence).toContainText('First message');
  await expectWidth(cadence, 384, 0.4);
  await expectWidth(limit, 128);
  await expectWidth(message, 'field');
  await expect.poll(async () => {
    const [selectBox, numericBox] = await Promise.all([cadence.boundingBox(), limit.boundingBox()]);
    return selectBox && numericBox
      ? Math.abs(selectBox.x + selectBox.width - numericBox.x - numericBox.width)
      : Infinity;
  }).toBeLessThan(1);

  await page.setViewportSize({ width: 390, height: 844 });
  await expectPlacement(cadence, 'stacked');
  await expectPlacement(limit, 'stacked');
  await expectPlacement(message, 'stacked');
  await expectWidth(cadence, 384);
  await expectWidth(limit, 128);
  await expectWidth(message, 'field');
  await expectResetGap();
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test('Guardrail edit separates generated fields from the Model picker at desktop and mobile widths', async ({ page }) => {
  await installGuardrails(page);
  await openGuardrails(page);
  await openGuardrail(page, 'PII detection');
  await editGuardrail(page);

  const drawer = guardrailPanel(page);
  const model = page.getByRole('button', { name: 'Model (required)', exact: true });
  const modelRow = drawer.locator('acorn-form-field').filter({ has: model });
  const message = drawer.getByRole('textbox', { name: 'Failure message (required)', exact: true });
  await expectWidth(message, 'field');
  await expectPlacement(model, 'horizontal');
  await expect(modelRow).toHaveCSS('border-block-start-width', '1px');

  await page.setViewportSize({ width: 390, height: 844 });
  await expectWidth(message, 'field');
  await expectPlacement(model, 'stacked');
  await expect(modelRow).toHaveCSS('border-block-start-width', '1px');
});

test('Model Access gives its select and model picker the same capped width', async ({ page }) => {
  await installModelAccess(page);
  await openModels(page);

  const mode = keyMode(page);
  const embedding = page.getByRole('button', { name: 'Choose embedding model', exact: true });
  await expectWidth(mode, 384);
  await expectWidth(embedding, 384);
  await chooseKeyMode(page, 'Bring your own keys');
  await expect(mode).toContainText('Bring your own keys');
  await expectWidth(mode, 384);
});

test('settings keep compact date and time inputs, honor width overrides, and give rich text the field', async ({ page }) => {
  await page.goto('/tests/browser/probes/settings-field-widths.html');
  const form = page.getByRole('form', { name: 'Settings width examples' });
  await expectWidth(form.getByLabel('Start date', { exact: true }), 128);
  await expectWidth(form.getByLabel('Start time', { exact: true }), 128);
  await expectWidth(form.getByLabel('Short code', { exact: true }), 128);
  await expectWidth(form.locator('acorn-rich-text-editor'), 'field');
});
