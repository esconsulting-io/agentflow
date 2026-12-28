import {addMcpVia} from './mcp-add-actions';
import {test,expect} from '@playwright/test';
import {installMcpSettings,fillCreate,auth,panel,openMcpSettings} from './mcp-settings-fixture';
import {connectionResults,confirmRemove,installMcpDiscovery,openServer,testServer} from './mcp-discovery-fixture';
import { clickSettledClose } from './drawer-actions';

test('saved-state recovery stays with the selected server when another removal is pending',async({page})=>{
 const api=await installMcpDiscovery(page);api.addServer('second-server',{display_name:'Second connector'});api.disconnectAfterDelete=true;
 await openServer(page);await confirmRemove(page);await expect(panel(page)).toContainText(/removal outcome is unknown/i);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));
 await page.getByRole('button',{name:'Manage Second connector',exact:true}).click();
 api.failReadAfterTest=true;await testServer(page).click();await expect(panel(page)).toContainText(/counts.*unconfirmed/i);
 api.settings.api.failures.clear();const writes=api.calls.filter(call=>call.operation!=='read-mcp-catalog').length;
 await panel(page).getByRole('button',{name:'Check saved state',exact:true}).click();
 await expect(panel(page).getByRole('heading',{name:'Second connector',exact:true})).toBeVisible();
 await expect(panel(page).getByText('Connection succeeded.',{exact:true})).toBeVisible();
 await expect(panel(page).getByRole('button',{name:'Check saved state',exact:true})).toHaveCount(0);
 await expect(connectionResults(page).getByRole('heading',{name:'Discovered tools',exact:true})).toBeFocused();
 expect(api.calls.filter(call=>call.operation!=='read-mcp-catalog')).toHaveLength(writes);
});

test('MCP catalog uses native Collection search, results and actions',async({page},testInfo)=>{
 await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');
 const collection=page.locator('acorn-collection').filter({has:page.getByRole('searchbox',{name:'Search MCPs',exact:true})});
 await expect(collection).toBeVisible();await expect(collection.getByRole('button',{name:'Manage Static connector',exact:true})).toBeVisible();await page.screenshot({path:testInfo.outputPath('mcp-collection-wide.png')});await collection.getByRole('searchbox',{name:'Search MCPs',exact:true}).fill('no such server');
 await expect(collection.getByRole('heading',{name:'No matching MCPs',exact:true})).toBeVisible();
 await collection.getByLabel('Clear search',{exact:true}).click();
 await expect(collection.getByRole('button',{name:'Manage Static connector',exact:true})).toBeVisible();
 await addMcpVia(page,'Custom');await expect(panel(page)).toBeVisible();
});
test('removing a header with the keyboard keeps focus in the header editor',async({page})=>{
 await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');await addMcpVia(page,'Custom');await fillCreate(page);await auth(page,'HTTP headers');
 await panel(page).getByRole('button',{name:'Add header',exact:true}).click();await panel(page).getByRole('button',{name:'Remove header 2',exact:true}).focus();await page.keyboard.press('Enter');
 await expect(panel(page).getByLabel('Header 1',{exact:true})).toBeFocused();
 await panel(page).getByRole('button',{name:'Create MCP',exact:true}).click();await expect(panel(page).getByLabel('Header 1',{exact:true})).toHaveAttribute('aria-invalid','true');await expect(panel(page).getByLabel('Header 1',{exact:true})).toBeFocused();
});
test('invalid endpoint and icon explain the refusal at the affected field',async({page})=>{
 await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');await addMcpVia(page,'Custom');await fillCreate(page);
 await panel(page).getByLabel('Endpoint URL (required)',{exact:true}).fill('http://docs.example.invalid/mcp');
 await expect(panel(page).getByText('Use an HTTPS URL without leading or trailing spaces.',{exact:true})).toBeVisible();await expect(panel(page).getByRole('button',{name:'Create MCP',exact:true})).toBeDisabled();
 await panel(page).getByLabel('Endpoint URL (required)',{exact:true}).fill('https://docs.example.invalid/mcp');await panel(page).getByLabel('Icon',{exact:true}).fill('http://example.invalid/icon.svg');await panel(page).getByRole('button',{name:'Create MCP',exact:true}).click();
 await expect(panel(page).getByLabel('Icon',{exact:true})).toHaveAttribute('aria-invalid','true');await expect(panel(page).getByLabel('Icon',{exact:true})).toBeFocused();
});
test('saved MCP tools retry keeps settings and credentials and does not run Test',async({page})=>{
 const api=await installMcpDiscovery(page);api.failure.set('read-mcp-catalog',{status:503,body:{message:'Saved read rejected'}});await openServer(page);await expect(panel(page).getByRole('button',{name:'Retry saved tools',exact:true})).toBeVisible();
 await panel(page).getByLabel('Description',{exact:true}).fill('Retain this draft');await panel(page).getByLabel('Header 1',{exact:true}).fill('Authorization');await panel(page).getByLabel('Value 1',{exact:true}).fill('synthetic-only');api.failure.clear();await panel(page).getByRole('button',{name:'Retry saved tools',exact:true}).click();
 await expect(panel(page).getByRole('article',{name:'remote_lookup',exact:true})).toBeVisible();await expect(panel(page).getByLabel('Description',{exact:true})).toHaveValue('Retain this draft');await expect(panel(page).getByLabel('Value 1',{exact:true})).toHaveValue('synthetic-only');expect(api.calls.filter(call=>call.operation==='test-mcp-server')).toHaveLength(0);
});
test('long MCP names keep the narrow editor usable at enlarged text',{ tag: '@responsive-only' }, async({page},testInfo)=>{
 const api=await installMcpSettings(page),name='International onboarding '+'UnbrokenProviderIdentifier'.repeat(10);api.servers.get('static-server')!.display_name=name;api.sync();await page.setViewportSize({width:390,height:844});await page.goto('/configuration/tools?section=mcp-servers');
 const identity=page.getByRole('button',{name:'Manage '+name,exact:true});await identity.focus();await expect(page.getByRole('tooltip')).toContainText(name);
 await identity.press('Enter');await openMcpSettings(page);await page.evaluate(()=>document.documentElement.style.fontSize='200%');
 await panel(page).getByLabel('Display name (required)',{exact:true}).focus();await expect(panel(page).getByLabel('Display name (required)',{exact:true})).toBeInViewport();await expect(panel(page).getByRole('button',{name:'Save',exact:true})).toHaveCount(0);await panel(page).getByLabel('Description',{exact:true}).fill('Unsaved editor preview');await panel(page).getByRole('button',{name:'Save',exact:true}).focus();await expect(panel(page).getByRole('button',{name:'Save',exact:true})).toBeInViewport();
 const bounds=await panel(page).boundingBox();expect(bounds!.height).toBeGreaterThan(750);expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBe(390);await page.screenshot({path:testInfo.outputPath('mcp-narrow-200.png')});
});

test('MCP descriptions have their own column and native rows open the matching settings',async({page})=>{
 await page.setViewportSize({width:1600,height:900});
 await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');
 const table=page.getByRole('table',{name:'MCPs',exact:true});
 await expect(table.getByRole('columnheader',{name:'Description',exact:true})).toBeVisible();
 const row=table.getByRole('row').filter({has:page.getByRole('button',{name:'Manage Static connector',exact:true})});
 await expect(row.getByRole('rowheader').locator('[data-acorn-table-description]')).toHaveCount(0);
 const description=row.getByRole('cell').filter({hasText:'Synthetic hosted CRM provider.'});
 await expect(description).toBeVisible();await expect(row).toHaveAttribute('tabindex','0');
 await description.click();await expect(panel(page).getByRole('heading',{name:'Static connector',exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));
 await row.focus();await page.keyboard.press('Enter');await expect(panel(page)).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));
 await row.focus();await page.keyboard.press('Space');await expect(panel(page)).toBeVisible();
});

test('healthy MCP catalog omits refresh controls and access recovery appears only on failure',async({page})=>{
 const api=await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');
 await expect(page.getByRole('button',{name:'Manage Static connector',exact:true})).toBeVisible();
 await expect(page.getByRole('button',{name:'Refresh servers',exact:true})).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Refresh workspace access',exact:true})).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Check saved state',exact:true})).toHaveCount(0);
 api.api.failures.set('host',503);await page.evaluate(()=>window.dispatchEvent(new FocusEvent('focus')));
 const retry=page.getByRole('button',{name:'Retry workspace access',exact:true});await expect(retry).toBeEnabled();
 api.api.failures.clear();await retry.click();await expect(retry).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Add MCP',exact:true})).toBeEnabled();
 await expect(page.getByRole('searchbox',{name:'Search MCPs',exact:true})).toBeFocused();
});
