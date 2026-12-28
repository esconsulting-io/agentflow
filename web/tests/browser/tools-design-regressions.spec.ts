import {createToolVia, toolCreateButton, toolCreationMenu} from './tools-creation-actions';
import { expect, test } from '@playwright/test';
import { installSettings } from './tools-settings-fixture';
import { installTools } from './tools-fixture';
import { installMaintenance } from './tools-maintenance-fixture';
import { installModules, chooseModule, source } from './tools-module-fixture';
import { installToolAuthoring } from './tool-authoring-fixture';
import { expectActionMenuIcons } from './table-actions';
import { clickSettledClose } from './drawer-actions';

test('tool rows open from any ordinary cell and compact switches keep their own action', async ({page}) => {
 await installMaintenance(page);await page.goto('/configuration/tools');
 const row=page.getByRole('row').filter({has:page.getByRole('button',{name:'View Fetch customer',exact:true})});
 await expect(row).toBeVisible({timeout:15_000});
 await expect(row).toHaveCSS('cursor','pointer');
 await expect(row.getByText('Enabled',{exact:true})).toHaveCount(0);
 const toggle=row.getByRole('switch',{name:'Fetch customer availability',exact:true});await expect(toggle).toBeChecked();
 await row.getByRole('cell').first().click();await expect(page.locator('#tool-details-panel')).toBeVisible();
 await clickSettledClose(page.getByRole('button',{name:'Close tool details',exact:true}));await toggle.click();
 const confirmation=page.getByRole('dialog',{name:'Disable Fetch customer?',exact:true});await expect(confirmation).toBeVisible();await expect(page.locator('#tool-details-panel')).toHaveCount(0);
 await confirmation.getByRole('button',{name:'Cancel',exact:true}).click();await expect(toggle).toBeChecked();await expect(toggle).toBeFocused();
});

test('Tools uses Collection actions, preserves availability at narrow widths and explains read-only access', async ({page}) => {
 const api = await installTools(page);await page.goto('/configuration/tools');
 await expect(page.getByRole('button',{name:/^Refresh\b/i})).toHaveCount(0);
 const collection = page.locator('acorn-collection').filter({has:page.getByRole('searchbox',{name:'Search tools',exact:true})});
 const body = page.locator('#agent-configuration-shell > [slot="main-content"] acorn-page-content');
 const heading = body.getByRole('heading', {name:'Tools',exact:true,level:1});
 const tabs = body.getByRole('tablist', {name:'Tools sections'});
 await expect(body.locator('acorn-surface-header')).toHaveCount(0);
 await expect(tabs).toHaveAttribute('data-acorn-tabs-list', 'grouped');
 await expect(heading).toBeVisible();
 await expect(page.getByRole('heading',{name:'Tools',exact:true,level:1})).toHaveCount(1);
 await expect.poll(async () => (await heading.boundingBox())!.y < (await tabs.boundingBox())!.y).toBe(true);
 const shellHeader = page.locator('#agent-configuration-shell > [slot="surface-header"] acorn-surface-header');
 await expect(shellHeader.getByRole('heading', {name:'Tools',exact:true,level:2})).toBeVisible();
 await page.getByRole('link',{name:'Skip to content',exact:true}).focus();
 await page.keyboard.press('Enter');
 await expect(heading).toBeFocused();
 await page.getByRole('button', { name: /^Show filters\b/ }).click();
 const filterSet=collection.locator(':scope > acorn-filter-set');
 await expect(filterSet).toHaveAccessibleName('Filter tools');
 await expect(filterSet.getByRole('button',{name:'Type',exact:true})).toBeVisible();
 await expect(toolCreateButton(page)).toBeEnabled();
 await expect(collection.getByRole('button',{name:'Upload tool',exact:true})).toHaveCount(0);
 await expect(collection.getByRole('button',{name:'Create via chat',exact:true})).toHaveCount(0);
 const menu=await toolCreationMenu(page);await expectActionMenuIcons(menu);await expect(menu.getByRole('menuitem',{name:'Create via chat',exact:true})).toBeEnabled();await expect(menu.getByRole('menuitem',{name:'Upload tool',exact:true})).toBeEnabled();await page.keyboard.press('Escape');await expect(toolCreateButton(page)).toBeFocused();
 await page.screenshot({path:test.info().outputPath('tools-wide.png'),fullPage:true});
 const contrast = await toolCreateButton(page).evaluate(button => {
  function luminance(color: string) {
   const scale = color.startsWith('color(srgb ') ? 1 : 255;
   const channels = color.match(/[\d.]+/g)!.slice(0, 3).map(Number);
   const weights = [.2126, .7152, .0722];
   return channels.reduce((sum, channel, index) => {
    const value = channel / scale;
    const linear = value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
    return sum + linear * weights[index]!;
   }, 0);
  }
  const { color, backgroundColor } = getComputedStyle(button);
  const foreground = luminance(color);
  const background = luminance(backgroundColor);
  return (Math.max(foreground, background) + .05) / (Math.min(foreground, background) + .05);
 });expect(contrast).toBeGreaterThanOrEqual(4.5);
 await page.setViewportSize({width:390,height:844});const table=page.getByRole('table',{name:'Tools',exact:true});
 await expect(table.getByRole('columnheader',{name:'Description',exact:true})).toBeHidden();
 await expect(table.getByRole('switch',{name:'Fetch customer availability',exact:true})).toBeInViewport();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.screenshot({path:test.info().outputPath('tools-narrow.png'),fullPage:true});
 await page.setViewportSize({width:390,height:560});
 const lastTool = table.getByRole('button',{name:'View Update customer',exact:true});
 await lastTool.scrollIntoViewIfNeeded();
 await expect(lastTool).toBeInViewport();
 await expect(shellHeader).toBeInViewport();
 await page.setViewportSize({width:390,height:844});
 await page.getByRole('searchbox',{name:'Search tools',exact:true}).fill('missing-tool');await expect(page.getByRole('heading',{name:'No matching tools',exact:true})).toBeVisible();
 await collection.getByRole('button',{name:'Clear filters',exact:true}).click();await expect(table.locator('tbody tr')).toHaveCount(8);
 api.host.permissions.manage=false;await page.reload();const upload=toolCreateButton(page);await expect(upload).toBeDisabled();await expect(page.getByText('Only an admin can add tools.',{exact:true})).toBeHidden();await page.keyboard.press('Tab');await upload.focus();await expect(upload).toHaveAccessibleDescription('Only an admin can add tools.');
});

test('Create menu supports keyboard selection, return focus and an unavailable chat path',async({page})=>{
 const api=await installTools(page);await page.goto('/configuration/tools');
 const create=toolCreateButton(page);await create.focus();await create.press('ArrowDown');
 const menu=page.getByRole('menu',{name:'Create tool',exact:true});
 await expect(menu).toBeFocused();await expect(menu).toHaveAttribute('aria-activedescendant',(await menu.getByRole('menuitem',{name:'Create via chat',exact:true}).getAttribute('id'))!);
 await page.keyboard.press('ArrowDown');await expect(menu).toHaveAttribute('aria-activedescendant',(await menu.getByRole('menuitem',{name:'Upload tool',exact:true}).getAttribute('id'))!);
 await page.keyboard.press('Enter');await expect(page.locator('#tool-upload-panel').getByRole('heading',{name:'Upload tool',exact:true})).toBeFocused();
 await clickSettledClose(page.getByRole('button',{name:'Close tool module',exact:true}));await expect(create).toBeFocused();
 api.host.authoring={send:false,read:true,updateContent:true,updateState:true,validate:true,register:true};await page.reload();await page.setViewportSize({width:390,height:844});
 await create.focus();await create.press('ArrowDown');
 const chat=menu.getByRole('menuitem',{name:'Create via chat',exact:true});await expect(chat).toBeDisabled();await expect(chat).toHaveAccessibleDescription('Tool authoring is unavailable in this workspace.');
 await expectActionMenuIcons(menu);
 await expect(menu).toBeInViewport();await expect(menu).toHaveAttribute('aria-activedescendant',(await menu.getByRole('menuitem',{name:'Upload tool',exact:true}).getAttribute('id'))!);
 await page.keyboard.press('Escape');await expect(create).toBeFocused();
});

test('same-name module replacement lists removed tools and requires confirmation',async({page})=>{
 const service=await installMaintenance(page);await page.goto('/configuration/tools');await createToolVia(page,'Upload tool');
 const panel=page.locator('#tool-upload-panel');await chooseModule(page,'/**\n * @tool\n * @name fetch_customer\n */\nexport function lookup(customer_id) {return {customer_id};}');
 await panel.getByRole('button',{name:'Validate',exact:true}).click();await expect(panel.getByRole('heading',{name:'Replace module',exact:true})).toBeVisible();await expect(panel).toContainText('create_ticket');
 await panel.getByRole('button',{name:'Review replacement',exact:true}).click();const dialog=page.getByRole('alertdialog',{name:'Replace customer_tools?',exact:true});await expect(dialog).toContainText('create_ticket');
 await page.screenshot({path:test.info().outputPath('replacement.png'),fullPage:true});
 expect(service.calls.some(call=>call.operation==='import-toolkit')).toBe(false);await dialog.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(panel.getByRole('button',{name:'Review replacement',exact:true})).toBeFocused();expect(service.source).toContain('create_ticket');
 await panel.getByRole('button',{name:'Review replacement',exact:true}).click();await dialog.getByRole('button',{name:'Remove tools and replace module',exact:true}).click();await expect(panel).toHaveCount(0);expect(service.source).not.toContain('create_ticket');
});

test('replacement cannot overwrite a module changed after validation',async({page})=>{
 const service=await installMaintenance(page);await page.goto('/configuration/tools');await createToolVia(page,'Upload tool');const panel=page.locator('#tool-upload-panel');await chooseModule(page);await panel.getByRole('button',{name:'Validate',exact:true}).click();await expect(panel.getByRole('button',{name:'Review replacement',exact:true})).toBeEnabled();
 service.records.get('t-06')!.revision++;
 await panel.getByRole('button',{name:'Review replacement',exact:true}).click();await expect(panel.getByRole('alert')).toContainText('Validate again');expect(service.calls.some(call=>call.operation==='import-toolkit')).toBe(false);
});

test('module lookup can retry without closing the selected tool',async({page})=>{
 const service=await installMaintenance(page);service.failures.set('list-toolkits',{status:503,message:'Module source unavailable.'});await page.goto('/configuration/tools');await page.getByRole('button',{name:'View Fetch customer',exact:true}).click();const panel=page.locator('#tool-details-panel');await expect(panel.getByRole('alert')).toContainText('Module source unavailable.');service.failures.clear();await panel.getByRole('button',{name:'Retry module source',exact:true}).click();await expect(panel.getByRole('link',{name:'Download module',exact:true})).toBeVisible();await expect(panel.getByRole('alert')).toHaveCount(0);
});

test('oversized files and edited source are blocked before validation',async({page})=>{
 const service=await installModules(page);await page.goto('/configuration/tools');await createToolVia(page,'Upload tool');const panel=page.locator('#tool-upload-panel');await chooseModule(page,'x'.repeat(500001));await expect(panel.getByRole('alert')).toContainText('500 KB');await expect(panel.getByRole('button',{name:'Validate',exact:true})).toBeDisabled();
 await chooseModule(page,source);await panel.getByLabel('Module source',{exact:true}).fill('é'.repeat(250001));await expect(panel.getByRole('alert')).toContainText('500 KB');await expect(panel.getByRole('button',{name:'Validate',exact:true})).toBeDisabled();expect(service.moduleCalls).toHaveLength(0);
});

test('tool execution restores focus after success and a rejected run',async({page})=>{
 const {api}=await installSettings(page);let fail=false;
 await page.route('**/demo/tools/manage.json*',async route=>{if(route.request().method()==='GET'){await route.fallback();return;}await route.fulfill(fail?{status:503,json:{message:'Try the run again.'}}:{json:{found:true}});});
 await page.goto('/configuration/tools');await page.getByRole('button',{name:'View Fetch customer',exact:true}).click();await page.locator('#tool-details-panel').getByRole('button',{name:'Configure tool test',exact:true}).click();const drawer=page.locator('acorn-panel[slot="companion"][label="Test Fetch customer"]'),run=drawer.getByRole('button',{name:'Run tool',exact:true});await run.click();await expect(drawer.getByRole('heading',{name:'Result',exact:true})).toBeVisible();await expect(run).toBeFocused();fail=true;await run.click();
 const rejectedRun=drawer.locator('acorn-inline-alert').filter({hasText:'Try the run again.'});
 await expect(rejectedRun.getByRole('alert')).toBeVisible();
 await expect(rejectedRun.getByRole('button',{name:'Run test again',exact:true})).toBeFocused();
});

test('authoring returns keyboard focus to Tools after creating a validated tool',async({page})=>{
 await installToolAuthoring(page);await page.goto('/configuration/tools');await createToolVia(page,'Create via chat');const draft=page.locator('#tool-draft-panel');await expect(draft.getByLabel('Name',{exact:true})).toHaveValue('lookup_account');await draft.getByRole('button',{name:'Validate',exact:true}).click();await expect(draft.getByRole('status')).toContainText('Structure validated');await draft.getByRole('button',{name:'Save tool',exact:true}).click();await expect(page.getByRole('button',{name:'View lookup_account',exact:true})).toBeVisible();await expect(page.getByRole('heading',{name:'Tools',exact:true,level:1})).toBeFocused();
});
