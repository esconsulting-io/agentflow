import {expect,test,type Locator} from '@playwright/test';
import {installGuardrails,guardrailsTable,openGuardrails} from './guardrails-fixture';
import { clickSettledClose } from './drawer-actions';

test.use({viewport:{width:1600,height:1000}});

async function capture(page: import('@playwright/test').Page,name:string){
 if(process.env.GUARDRAILS_CAPTURE_DIR)await page.screenshot({path:test.info().outputPath(`${name}.png`),fullPage:true});
}

async function expectFieldLayout(control: Locator, layout: 'horizontal' | 'stacked', fullWidth = false) {
 await expect(control).toBeVisible();
 await expect.poll(() => control.evaluate((node, fillsField) => {
  const field = node.closest('acorn-form-field');
  const label = field?.shadowRoot?.querySelector('.identity');
  if (!field || !label) return 'unmeasured';
  const box = node.getBoundingClientRect();
  const labelBox = label.getBoundingClientRect();
  if (fillsField && Math.abs(box.width - field.getBoundingClientRect().width) >= 1) return 'narrow';
  if (labelBox.bottom <= box.top + 1) return 'stacked';
  if (labelBox.right <= box.left + 1) return 'horizontal';
  return 'overlapping';
 }, fullWidth)).toBe(layout);
}

const dropdown = (surface: Locator, name: string) =>
 surface.getByRole('combobox', { name, exact: true }).and(surface.locator('button'));

async function selectOption(dialog: Locator, name: string, option: string) {
 await dropdown(dialog, name).click();
 await dialog.getByRole('option', { name: option, exact: true }).click();
 await expect(dropdown(dialog, name)).toContainText(option);
 await expect(dropdown(dialog, name)).toHaveAttribute('aria-expanded', 'false');
}

test('local/guardrail.create.action.opens-configured-form',async({page})=>{
 await installGuardrails(page);
 await openGuardrails(page);
 await page.getByRole('button',{name:'Create Guardrail',exact:true}).click();
 const dialog = page.getByRole('dialog', { name: 'Create Guardrail', exact: true });
 await expect(dialog).toBeVisible();
 await expect(dialog.locator('form')).toHaveCount(1);
 const close = dialog.locator('header').getByRole('button', { name: 'Close Create Guardrail', exact: true });
 const footer = dialog.locator('footer');
 await expect(close).toBeInViewport();
 await expect(dialog.locator('[data-acorn-drawer-close]')).toHaveCount(1);
 await expect(footer.getByRole('button')).toHaveCount(1);
 await expect(footer.getByRole('button', { name: 'Create guardrail', exact: true })).toBeVisible();
 await expect(dialog.getByRole('region', { name: 'Guardrail details', exact: true })).toBeVisible();
 await expect(dialog.getByRole('region', { name: 'When it runs', exact: true })).toBeVisible();
 await expect(dialog.getByRole('region', { name: 'Evaluation', exact: true })).toBeVisible();
 const name = dialog.getByRole('textbox', { name: 'Guardrail name (required)', exact: true });
 const interval = dialog.getByRole('spinbutton', { name: 'Message interval (required)', exact: true });
 const model = dialog.getByRole('button', { name: 'Model (required)', exact: true });
 const policy = dialog.getByRole('textbox', { name: 'Policy (required)', exact: true });
 const failure = dialog.getByRole('textbox', { name: 'Failure message (required)', exact: true });
 const modelRow = dialog.locator('acorn-form-field').filter({
  has: page.getByRole('button', { name: 'Model (required)', exact: true }),
 });
 const compactDropdowns = ['Applies to', 'Execution mode', 'Cadence'].map(label => dropdown(dialog, label));
 for (const control of compactDropdowns) await expectFieldLayout(control, 'horizontal');
 const [stage, mode, cadence] = compactDropdowns;
 await expect(stage).toContainText('Prompt');
 await expect(mode).toContainText('Background');
 await expect(cadence).toContainText('Every turn');
 await expect(dropdown(dialog, 'On violation')).toHaveCount(0);
 await expectFieldLayout(name, 'horizontal');
 await expectFieldLayout(interval, 'horizontal');
 await expectFieldLayout(model, 'horizontal');
 await expect(modelRow).toHaveCSS('border-block-start-width', '1px');
 await expectFieldLayout(policy, 'stacked', true);
 await expectFieldLayout(failure, 'stacked', true);
 await expect(page.getByRole('textbox',{name:'Guardrail name (required)',exact:true})).toBeVisible();
 await expect(page.getByText('Name is required.',{exact:true})).toHaveCount(0);
 await expect(page.getByRole('textbox',{name:'Guardrail description',exact:true})).toBeVisible();
 await expect(page.getByRole('button',{name:'Model (required)',exact:true})).toBeVisible();
 await expect(page.getByRole('textbox',{name:'Policy (required)',exact:true})).toBeVisible();
 await expect(page.getByText('Policy is required.',{exact:true})).toHaveCount(0);
 await expect(page.getByRole('spinbutton',{name:'Message interval (required)',exact:true})).toHaveValue('1');
 await expect(failure).toHaveValue('This message did not satisfy the configured guardrail.');
 await expect(page.getByRole('button',{name:'Create guardrail',exact:true})).toBeDisabled();
 await capture(page,'guardrail-create-desktop');
 const drawerBody=page.getByRole('dialog',{name:'Create Guardrail',exact:true}).locator('[data-acorn-drawer-body]');
 await drawerBody.evaluate(element=>{element.scrollTop=element.scrollHeight;});
 await expect(page.getByRole('heading',{name:'Create Guardrail',exact:true})).toBeVisible();
 await expect(close).toBeInViewport();
 await expect(page.getByRole('spinbutton',{name:'Message interval (required)',exact:true})).toBeVisible();
 await expect(page.getByRole('button',{name:'Create guardrail',exact:true})).toBeVisible();
 await capture(page,'guardrail-create-desktop-bottom');
 await drawerBody.evaluate(element=>{element.scrollTop=0;});
 await page.setViewportSize({width:390,height:844});
 await expect(page.getByRole('dialog',{name:'Create Guardrail',exact:true})).toBeVisible();
 await expect(page.getByRole('button',{name:'Create guardrail',exact:true})).toBeDisabled();
 for (const control of compactDropdowns) await expectFieldLayout(control, 'stacked');
 await expectFieldLayout(name, 'stacked');
 await expectFieldLayout(interval, 'stacked');
 await expectFieldLayout(model, 'stacked');
 await expect(modelRow).toHaveCSS('border-block-start-width', '1px');
 await expect(close).toBeInViewport();
 await expectFieldLayout(policy, 'stacked', true);
 await expectFieldLayout(failure, 'stacked', true);
 await capture(page,'guardrail-create-phone');
 await stage.press('Enter');
 await expect(dialog.getByRole('option', { name: 'Response', exact: true })).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(dialog).toBeVisible();
 await expect(stage).toBeFocused();
 await expect(stage).toContainText('Prompt');
 await selectOption(dialog, 'Cadence', 'First message');
 await failure.fill('');
 await selectOption(dialog, 'Applies to', 'Response');
 await expect(failure).toHaveCount(0);
 const violation = dropdown(dialog, 'On violation');
 const violationRow = dialog.locator('acorn-form-field').filter({
  has: page.getByRole('combobox', { name: 'On violation', exact: true }).and(page.locator('button')),
 });
 await expectFieldLayout(violation, 'stacked');
 await expect(modelRow).toHaveCSS('border-block-start-width', '1px');
 await expect(violationRow).toHaveCSS('border-block-start-width', '1px');
 await expect(violation).toContainText('Correct the response');
 await selectOption(dialog, 'On violation', 'Replace the answer with the failure message');
 await violation.scrollIntoViewIfNeeded();
 await capture(page,'guardrail-create-phone-response');
 await page.setViewportSize({width:1600,height:1000});
 await expectFieldLayout(violation, 'horizontal');
 await expect(violationRow).toHaveCSS('border-block-start-width', '1px');
 await violation.scrollIntoViewIfNeeded();
 await capture(page,'guardrail-create-desktop-response');
 await selectOption(dialog, 'Execution mode', 'Blocking');
 await expect(failure).toBeVisible();
 await expect(failure).toHaveAccessibleDescription(/after correction attempts/);
 await expect(modelRow).toHaveCSS('border-block-start-width', '1px');
 await expect(violationRow).toHaveCSS('border-block-start-width', '1px');
 await selectOption(dialog, 'Applies to', 'Prompt');
 await expect(violation).toHaveCount(0);
 await expect(cadence).toContainText('First message');
});

test('local/guardrail.create.saves-and-opens-created-guardrail',async({page})=>{
 const api=await installGuardrails(page);
 await openGuardrails(page);
 await page.getByRole('button',{name:'Create Guardrail',exact:true}).click();
 await page.getByRole('textbox',{name:'Guardrail name (required)',exact:true}).fill('Customer privacy');
 await page.getByRole('textbox',{name:'Guardrail description',exact:true}).fill('Protect customer information.');
 await page.getByRole('textbox',{name:'Policy (required)',exact:true}).fill('Do not reveal customer data.');
 await expect(page.getByRole('button',{name:'Create guardrail',exact:true})).toBeDisabled();
 await page.getByRole('button',{name:'Model (required)',exact:true}).click();
 await page.getByRole('option',{name:/mini/i}).click();
 const createDrawer = page.getByRole('dialog', { name: 'Create Guardrail', exact: true });
 await expect(createDrawer.getByText('Model ID', { exact: true })).toHaveCount(0);
 await expect(createDrawer.getByRole('button', { name: 'Copy model ID', exact: true })).toHaveCount(0);
 const failure = createDrawer.getByRole('textbox', { name: 'Failure message (required)', exact: true });
 const submit = createDrawer.getByRole('button', { name: 'Create guardrail', exact: true });
 await failure.fill('');
 await expect(submit).toBeDisabled();
 await selectOption(createDrawer, 'Applies to', 'Response');
 await expect(failure).toHaveCount(0);
 await expect(submit).toBeEnabled();
 await selectOption(createDrawer, 'Execution mode', 'Blocking');
 await selectOption(createDrawer, 'Cadence', 'First message');
 await selectOption(createDrawer, 'On violation', 'Replace the answer with the failure message');
 await expect(submit).toBeDisabled();
 await failure.fill('Please remove customer data.');
 await submit.click();
 await expect(guardrailsTable(page).getByRole('button',{name:'Customer privacy',exact:true})).toBeVisible();
 await expect(page.getByRole('heading',{name:'Customer privacy',exact:true})).toBeVisible();
 expect(api.calls.find(call=>call.view==='tenant-create')?.body).toMatchObject({request:{
  name:'Customer privacy',description:'Protect customer information.',stage:'response',execution_mode:'blocking',
  model:'openai/mini',policy:'Do not reveal customer data.',replacement_message:'Please remove customer data.',
  cadence:'first_message',check_every_n_messages:1,on_violation:'replace',
 }});
});

test('local/guardrail.create.background-response-saves-with-hidden-failure-message',async({page})=>{
 const api=await installGuardrails(page);
 await openGuardrails(page);
 await page.getByRole('button',{name:'Create Guardrail',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'Create Guardrail',exact:true});
 await dialog.getByRole('textbox',{name:'Guardrail name (required)',exact:true}).fill('Background response guardrail');
 await dialog.getByRole('textbox',{name:'Policy (required)',exact:true}).fill('Check responses for sensitive data.');
 await dialog.getByRole('button',{name:'Model (required)',exact:true}).click();
 await dialog.getByRole('option',{name:/mini/i}).click();
 const failure=dialog.getByRole('textbox',{name:'Failure message (required)',exact:true});
 await failure.fill('');
 await selectOption(dialog,'Applies to','Response');
 await expect(failure).toHaveCount(0);
 await dialog.getByRole('button',{name:'Create guardrail',exact:true}).click();
 await expect(guardrailsTable(page).getByRole('button',{name:'Background response guardrail',exact:true})).toBeVisible();
 expect(api.calls.find(call=>call.view==='tenant-create')?.body).toMatchObject({request:{
  stage:'response',execution_mode:'background',replacement_message:'This message did not satisfy the configured guardrail.',
 }});
});

test('local/guardrail.create.dismiss-returns-focus-without-writing',async({page})=>{
 const api=await installGuardrails(page);
 await openGuardrails(page);
 const action=page.getByRole('button',{name:'Create Guardrail',exact:true});
 await action.click();
 const dialog=page.getByRole('dialog',{name:'Create Guardrail',exact:true});
 const close=dialog.locator('header').getByRole('button',{name:'Close Create Guardrail',exact:true});
 await close.press('Enter');
 await expect(dialog).toHaveCount(0);
 await expect(action).toBeFocused();
 await action.click();
 await page.getByRole('textbox',{name:'Guardrail name (required)',exact:true}).fill('Draft guardrail');
 await page.keyboard.press('Escape');
 await expect(page.getByRole('alertdialog',{name:'Unsaved guardrail draft',exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(page.getByRole('textbox',{name:'Guardrail name (required)',exact:true})).toHaveValue('Draft guardrail');
 await clickSettledClose(close);
 await expect(page.getByRole('alertdialog',{name:'Unsaved guardrail draft',exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(page.getByRole('dialog',{name:'Create Guardrail',exact:true})).toHaveCount(0);
 await expect(action).toBeFocused();
 expect(api.calls.some(call=>call.view==='tenant-create')).toBe(false);
});

test('local/guardrail.create.rejected-save-keeps-draft-for-retry',async({page})=>{
 const api=await installGuardrails(page);
 api.reject='tenant-create';
 await openGuardrails(page);
 await page.getByRole('button',{name:'Create Guardrail',exact:true}).click();
 await page.getByRole('textbox',{name:'Guardrail name (required)',exact:true}).fill('Retry guardrail');
 await page.getByRole('button',{name:'Model (required)',exact:true}).click();
 await page.getByRole('option',{name:/mini/i}).click();
 await page.getByRole('textbox',{name:'Policy (required)',exact:true}).fill('Keep sensitive data private.');
 await page.getByRole('textbox',{name:'Failure message (required)',exact:true}).fill('Please revise your request.');
 const submit=page.getByRole('button',{name:'Create guardrail',exact:true});
 await submit.click();
 await expect(page.getByRole('alert').filter({hasText:'Couldn’t create guardrail.'})).toBeVisible();
 await capture(page,'guardrail-create-retry');
 await expect(page.getByRole('textbox',{name:'Guardrail name (required)',exact:true})).toHaveValue('Retry guardrail');
 api.reject='';
 await submit.click();
 await expect(guardrailsTable(page).getByRole('button',{name:'Retry guardrail',exact:true})).toBeVisible();
});
