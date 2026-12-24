import {expect,test,type Page} from '@playwright/test';
import {installGuardrails,guardrailsTable,guardrailPanel,openGuardrails,openGuardrail,editGuardrail} from './guardrails-fixture';
import { clickSettledClose } from './drawer-actions';
test.use({viewport:{width:1600,height:1000}});
async function capture(page:Page,name:string){if(process.env.GUARDRAILS_CAPTURE_DIR)await page.screenshot({path:test.info().outputPath(`${name}.png`),fullPage:true});}

test('Guardrails shows provider logos in the Model column and picker', async ({ page }) => {
 const api = await installGuardrails(page);
 const mini = 'openai/gpt-5.4-mini', routedMini = 'openrouter/openai/gpt-5.4-mini';
 const safeguard = 'openrouter/openai/gpt-oss-safeguard-20b';
 const preferredName = 'Tenant Approved PII Classifier';
 api.guardrails[0].model = mini;
 api.guardrails[0].allowed_models = [mini, ' ', safeguard, mini, routedMini];
 api.guardrails[1].model = safeguard;
 api.models = [
  { id: mini, label: preferredName, provider: 'OpenAI' },
  { id: routedMini, label: preferredName, provider: 'OpenRouter' },
  { id: safeguard, label: 'GPT-OSS Safeguard 20B', provider: 'OpenRouter' },
 ];
 await openGuardrails(page);
 const table = guardrailsTable(page);
 const cell = table.getByRole('cell', { name: preferredName, exact: true });
 await expect(cell.locator('acorn-model-chip svg path')).toBeVisible();
 await expect(table.getByRole('cell', { name: 'GPT-OSS Safeguard 20B', exact: true }).locator('acorn-model-chip svg circle')).toBeVisible();
 await expect(table.getByRole('row', { name: /Maximum response length/ }).getByRole('cell', { name: '—', exact: true })).toBeVisible();
 await capture(page, 'model-chips-table');

 const search = page.getByRole('searchbox', { name: 'Search guardrails', exact: true });
 for (const query of [preferredName, mini]) {
  await search.fill(query);
  await expect(table.locator('tbody tr')).toHaveCount(1);
 }
 await search.fill('');
 await openGuardrail(page);
 await editGuardrail(page);
 const picker = guardrailPanel(page).locator('acorn-model-picker').getByRole('button', { name: 'Model (required)', exact: true });
 await expect(picker.locator('acorn-model-chip svg')).toBeVisible();
 await expect(picker).toHaveAccessibleDescription(`OpenAI - ${preferredName}`);
 await picker.press('Enter');
 const safeguardOption = page.getByRole('option', { name: 'GPT-OSS Safeguard 20B', exact: true });
 const directOption = page.getByRole('group', { name: 'OpenAI', exact: true }).getByRole('option', { name: preferredName, exact: true });
 const routedOption = page.getByRole('group', { name: 'OpenRouter', exact: true }).getByRole('option', { name: preferredName, exact: true });
 for (const [option, provider] of [[directOption, 'openai'], [routedOption, 'openrouter'], [safeguardOption, 'openrouter']] as const) {
  const graphic = option.locator('[data-acorn-row-icon]');
  await expect(graphic).toHaveAttribute('aria-hidden', 'true');
  const logo = graphic.locator('use');
  await expect(logo).toHaveAttribute('href', new RegExp(`model-provider-icons.*#${provider}$`));
  await expect.poll(() => logo.evaluate(node => (node as unknown as SVGUseElement).getBBox().width)).toBeGreaterThan(0);
 }
 await capture(page, 'model-chip-picker-options');
 await page.getByRole('combobox', { name: 'Search models', exact: true }).fill('openrouter');
 await expect(directOption).toHaveCount(0);
 await routedOption.click();
 await expect(picker).toHaveAccessibleDescription(`OpenRouter - ${preferredName}`);
 const selectedText = picker.locator('[data-acorn-badge-label]');
 await expect.poll(() => selectedText.evaluate(label => label.scrollWidth <= label.clientWidth)).toBe(true);
 await picker.press('Enter');
 await safeguardOption.click();
 await expect(picker).toHaveAccessibleDescription('GPT-OSS Safeguard 20B');
 await expect(picker.locator('acorn-model-chip svg circle')).toBeVisible();
 await capture(page, 'model-chip-picker');
 await guardrailPanel(page).getByRole('button', { name: 'Save', exact: true }).click();
 await expect.poll(() => api.inspect()[0].model).toBe(safeguard);
});

test('Tenant edit keeps the read-only Model ID aligned and copyable', async ({ page, context }) => {
 await installGuardrails(page);
 await context.grantPermissions(['clipboard-read', 'clipboard-write']);
 await openGuardrails(page);
 await openGuardrail(page);
 await editGuardrail(page);

 const details = guardrailPanel(page);
 await expect(details.getByRole('heading', { name: 'PII detection', exact: true })).toBeVisible();
 await expect(details.getByRole('textbox', { name: 'Policy (required)', exact: true })).toBeVisible();
 const modelId = details.getByRole('group', { name: 'Model ID', exact: true });
 await expect(modelId.getByText('openai/mini', { exact: true })).toBeVisible();
 const labelBox = await details.getByText('Model ID', { exact: true }).boundingBox();
 const valueBox = await modelId.getByText('openai/mini', { exact: true }).boundingBox();
 expect(labelBox).not.toBeNull();
 expect(valueBox).not.toBeNull();
 expect(Math.abs(labelBox!.y - valueBox!.y)).toBeLessThan(10);
 await modelId.getByRole('button', { name: 'Copy model ID', exact: true }).press('Enter');
 await expect(modelId.getByRole('status')).toHaveText('Model ID copied.');
 expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('openai/mini');
});

test('Duplicate model names keep their routes visible and copyable', async ({ page, context }) => {
 const api = await installGuardrails(page);
 const first = 'openrouter/openai/shared-model', second = 'openrouter/other/shared-model';
 const name = 'Approved Coverage Model for International Customer Support and Policy Classification';
 api.guardrails[0].model = first;
 api.guardrails[0].allowed_models = [first, second];
 api.guardrails[1].model = second;
 api.models = [{ id: first, label: name, provider: 'OpenRouter' }, { id: second, label: name, provider: 'OpenRouter' }];
 await context.grantPermissions(['clipboard-read', 'clipboard-write']);
 await openGuardrails(page);

 const table = guardrailsTable(page);
 await expect(table.getByRole('row', { name: /PII detection/ }).getByText(`${name} · ${first}`, { exact: true })).toBeVisible();
 await expect(table.getByRole('row', { name: /Adherence detection/ }).getByText(`${name} · ${second}`, { exact: true })).toBeVisible();
 await openGuardrail(page);
 const details = guardrailPanel(page);
 await page.setViewportSize({ width: 390, height: 844 });
 const modelName = details.getByText(name, { exact: true });
 await expect(modelName).toBeVisible();
 await expect.poll(() => modelName.evaluate(label => label.scrollWidth <= label.clientWidth)).toBe(true);
 await expect(details.getByText(first, { exact: true })).toBeVisible();
 const copy = details.getByRole('button', { name: 'Copy model ID', exact: true });
 await copy.press('Enter');
 await expect(details.getByRole('status').filter({ hasText: 'Model ID copied.' })).toBeVisible();
 expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(first);
 await capture(page, 'model-chip-details-phone');

 await editGuardrail(page);
 const picker = details.getByRole('button', { name: 'Model (required)', exact: true });
 await picker.click();
 await expect(page.getByRole('option', { name: `${name} · ${first}`, exact: true })).toBeVisible();
 const secondOption = page.getByRole('option', { name: `${name} · ${second}`, exact: true });
 await expect(secondOption).toBeVisible();
 await secondOption.click();
 await expect(picker).toHaveAccessibleDescription(`${name} · ${second}`);
 const selection = picker.locator('[data-acorn-badge-label]');
 await expect.poll(() => selection.evaluate(label => label.scrollWidth <= label.clientWidth)).toBe(true);
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('Guardrails native composition, keyboard and rendered evidence',async({page})=>{
 const api=await installGuardrails(page);await openGuardrails(page);await expect(guardrailsTable(page).locator('tbody tr')).toHaveCount(3);await capture(page,'gp01-collection-wide');
 await openGuardrail(page);await editGuardrail(page);await guardrailPanel(page).getByRole('textbox',{name:'Policy (required)',exact:true}).fill('Preview policy changes');await expect(guardrailPanel(page).getByRole('button',{name:'Save',exact:true})).toBeEnabled();await capture(page,'gp04-tenant-draft-wide');
 for(const dir of ['ltr','rtl']){await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.locator('html').evaluate((el,d)=>el.setAttribute('dir',d),dir);await expect(guardrailPanel(page).getByRole('button',{name:'Save',exact:true})).toBeVisible();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await guardrailPanel(page).getByRole('button',{name:'Save',exact:true}).scrollIntoViewIfNeeded();await expect(guardrailPanel(page).getByRole('button',{name:'Save',exact:true})).toBeInViewport({ratio:1});await expect(guardrailPanel(page).getByRole('button',{name:'Clear changes',exact:true})).toBeInViewport({ratio:1});await capture(page,`gp04-tenant-draft-narrow-${dir}`);}
 await page.setViewportSize({width:1600,height:1000});await page.locator('html').evaluate(el=>el.setAttribute('dir','ltr'));await clickSettledClose(guardrailPanel(page).getByRole('button',{name:'Close guardrail details',exact:true}));await expect(guardrailsTable(page).getByRole('button',{name:'PII detection',exact:true})).toBeFocused();
 const mentions=page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Mentions',exact:true});await mentions.press('Enter');await expect(page.getByRole('button',{name:'Keep editing',exact:true})).toBeFocused();await capture(page,'gp06-keep-discard');await page.getByRole('button',{name:'Keep editing',exact:true}).press('Enter');await expect(mentions).toBeFocused();await openGuardrail(page);await guardrailPanel(page).getByRole('button',{name:'Clear changes',exact:true}).click();await clickSettledClose(guardrailPanel(page).getByRole('button',{name:'Close guardrail details',exact:true}));
 api.effective.resource_bindings=[{resource_type:'guardrail',resource_id:'pii_detection',scope_type:'product',scope_id:'atlas',binding_document:{enabled:true}},{resource_type:'guardrail',resource_id:'maximum_response_length',scope_type:'department',scope_id:'customer-success',binding_document:{enabled:false}}];await openGuardrails(page,false);await expect(guardrailsTable(page).getByRole('row',{name:/PII detection/})).toContainText('Product override');await capture(page,'gp05-scoped-provenance');await openGuardrail(page);await expect(guardrailPanel(page).getByRole('button',{name:'Edit configuration',exact:true})).toHaveCount(0);await capture(page,'gp05-scoped-readonly');
});

test('Long multilingual guardrail identity and description remain usable on a phone',async({page})=>{
 const api=await installGuardrails(page),name='Customer information protection · 個人情報保護 · '+ 'VeryLongGuardrailIdentity'.repeat(5);
 api.guardrails[0].label=name;api.guardrails[0].description=('Review personally identifying information across every customer channel. 説明を確認してください。 ').repeat(8);
 await openGuardrails(page);await page.setViewportSize({width:390,height:844});await expect(guardrailsTable(page).getByRole('button',{name,exact:true})).toBeVisible();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await capture(page,'gp01-long-identity-narrow');
 await openGuardrail(page, name);
 const details = guardrailPanel(page);
 await expect(details.getByRole('heading', { name, exact: true })).toBeVisible();
 const summary = details.locator('.item-information-stacked');
 await expect(summary.getByRole('term')).toHaveText('Description');
 const description = summary.getByRole('definition').locator('acorn-text > span');
 await expect(description).toHaveCSS('-webkit-line-clamp', '3');
 const main = details.locator('.item-detail-content > acorn-box > acorn-stack');
 await expect(main.locator(':scope > hr')).toHaveCount(2);
 await expect(main.locator(':scope > .item-information-flush').getByRole('term')).toHaveText(['Applies to', 'Execution mode', 'Evaluator']);
 await expect(main.getByRole('region', { name: 'Configuration', exact: true })).toBeVisible();

 await editGuardrail(page);
 await details.getByRole('textbox', { name: 'Policy (required)', exact: true }).fill('Long content draft');
 const save = details.getByRole('button', { name: 'Save', exact: true });
 await save.scrollIntoViewIfNeeded();
 await expect(save).toBeInViewport({ ratio: 1 });
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
 await capture(page, 'gp04-long-description-narrow');
 await clickSettledClose(details.getByRole('button', { name: 'Close guardrail details', exact: true }));
 await expect(guardrailsTable(page).getByRole('button', { name, exact: true })).toBeFocused();
});
