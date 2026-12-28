import {test,expect} from '@playwright/test';
import type {Page} from '@playwright/test';
import {installMcpCatalog,card,install,deferred} from './mcp-catalog-fixture';
import {installMcpSettings,panel} from './mcp-settings-fixture';
import {addMcpVia} from './mcp-add-actions';
import { clickSettledClose } from './drawer-actions';

async function addMcpWithKeyboard(page: Page, method: 'From catalog' | 'Custom') {
 await page.getByRole('button', { name: 'Add MCP', exact: true }).press('Enter');
 await expect(page.getByRole('menu', { name: 'Add MCP', exact: true })).toBeFocused();
 await page.keyboard.press(method === 'From catalog' ? 'Home' : 'End');
 await page.keyboard.press('Enter');
}

test('MCP management defers catalog browsing to Add and retains the saved list on return',async({page})=>{
 const api=await installMcpCatalog(page);await page.goto('/configuration/tools?section=mcp-servers');
 const table=page.getByRole('table',{name:'MCPs',exact:true}),search=page.getByRole('searchbox',{name:'Search MCPs',exact:true}),add=page.getByRole('button',{name:'Add MCP',exact:true});
 await expect(table).toBeVisible();await expect(page.getByRole('region',{name:'MCP Catalog',exact:true})).toHaveCount(0);
 expect(api.calls.filter(call=>call.operation==='list-mcp-catalog')).toHaveLength(0);
 await search.fill('repository');await table.getByRole('button',{name:'Server',exact:true}).click();
 const tabs=page.locator('[data-acorn-tabs-list]'),initialTabs=await tabs.boundingBox();
 await add.focus();await page.keyboard.press('Enter');const menu=page.getByRole('menu',{name:'Add MCP',exact:true});
 await expect(menu.getByRole('menuitem')).toHaveText(['From catalog','Custom']);
 await menu.getByRole('menuitem',{name:'From catalog',exact:true}).click();
 await expect(page.getByRole('heading',{name:'MCP Catalog',exact:true})).toBeFocused();await expect(card(page)).toBeVisible();
 await expect(table).toBeVisible();
 const catalogPanel=page.locator('#mcp-catalog-panel'),split=page.locator('.agents-workspace-split');
 const bounds=(await catalogPanel.boundingBox())!,splitBounds=(await split.boundingBox())!;
 expect(bounds.y).toBeCloseTo(splitBounds.y,0);
 expect(bounds.x).toBeGreaterThan(splitBounds.x);
 expect(await tabs.boundingBox()).toEqual(initialTabs);
 await expect(page.locator('.agents-resource-drawer-backdrop')).toBeVisible();
 expect(await catalogPanel.evaluate(element=>element.closest('acorn-split-layout')?.classList.contains('agents-workspace-split'))).toBe(true);
 await page.keyboard.press('Escape');
 await expect(table).toBeVisible();await expect(search).toHaveValue('repository');await expect(table.getByRole('columnheader',{name:'Server',exact:true})).toHaveAttribute('aria-sort','descending');
 await expect(add).toBeFocused();await expect(page.getByRole('region',{name:'MCP Catalog',exact:true})).toHaveCount(0);
 await addMcpVia(page,'From catalog');await expect(card(page)).toBeVisible();await page.setViewportSize({width:390,height:844});await expect(table).toBeHidden();await clickSettledClose(page.getByRole('button',{name:'Close MCP catalog',exact:true}));await expect(table).toBeVisible();await expect(add).toBeFocused();
});

test('Custom opens the server form without reading the provider catalog',async({page})=>{
 const api=await installMcpSettings(page);await page.goto('/configuration/tools?section=mcp-servers');
 const add=page.getByRole('button',{name:'Add MCP',exact:true});await add.click();
 const menu=page.getByRole('menu',{name:'Add MCP',exact:true});await expect(menu.getByRole('menuitem',{name:'From catalog',exact:true})).toBeDisabled();
 await menu.getByRole('menuitem',{name:'Custom',exact:true}).click();await expect(panel(page)).toBeVisible();
 await expect(panel(page).getByLabel('Endpoint URL',{exact:true})).toBeVisible();expect(api.calls).toHaveLength(0);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));await expect(add).toBeFocused();
});

test('returning from the catalog retains the saved table position at narrow widths',async({page})=>{
 await page.setViewportSize({width:390,height:844});await installMcpCatalog(page);await page.goto('/configuration/tools?section=mcp-servers');
 const table=page.getByRole('table',{name:'MCPs',exact:true});await expect(table).toBeVisible();
 await page.getByRole('button',{name:'Show all columns for MCPs',exact:true}).click();
 const scrollPosition=()=>table.evaluate(element=>{let node=element.parentElement;while(node&&node.scrollWidth<=node.clientWidth)node=node.parentElement;return node?.scrollLeft??0;});
 await table.evaluate(element=>{let node=element.parentElement;while(node&&node.scrollWidth<=node.clientWidth)node=node.parentElement;if(node)node.scrollLeft=160;});
 const saved=await scrollPosition();expect(saved).toBeGreaterThan(0);
 await addMcpVia(page,'From catalog');await expect(card(page)).toBeVisible();await clickSettledClose(page.getByRole('button',{name:'Close MCP catalog',exact:true}));
 await expect(table).toBeVisible();await expect(page.getByRole('button',{name:'Add MCP',exact:true})).toBeFocused();expect(await scrollPosition()).toBe(saved);expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test('catalog installation blocks leaving while pending and returns to the new saved MCP',async({page})=>{
 const api=await installMcpCatalog(page),pending=deferred();api.before=async call=>{if(call.operation==='install-mcp-catalog')await pending.promise;};
 await page.goto('/configuration/tools?section=mcp-servers');await page.getByRole('button',{name:'Add MCP',exact:true}).click();await page.getByRole('menuitem',{name:'From catalog',exact:true}).click();
 await install(page).click();const back=page.getByRole('button',{name:'Close MCP catalog',exact:true});await clickSettledClose(back);await expect(page.locator('#mcp-catalog-panel')).toBeVisible();
 await page.getByRole('tab',{name:'MCPs',exact:true}).press('Home');await expect(page.getByRole('tab',{name:'MCPs',exact:true})).toHaveAttribute('aria-selected','true');
 pending.resolve();await expect(card(page).getByRole('button',{name:'Installed',exact:true})).toBeDisabled();await expect(back).toBeEnabled();await clickSettledClose(back);
 await expect(page.getByRole('table',{name:'MCPs',exact:true})).toContainText('Example CRM');expect(api.calls.filter(call=>call.operation==='install-mcp-catalog')).toHaveLength(1);
});

test('catalog and custom creation share one drawer',async({page})=>{
 const catalog=await installMcpCatalog(page);await installMcpSettings(page,catalog.api);catalog.api.host.mcpCatalog=catalog.capabilities;
 await page.goto('/configuration/tools?section=mcp-servers');await addMcpVia(page,'From catalog');await expect(card(page)).toBeVisible();
 await addMcpWithKeyboard(page,'Custom');await expect(panel(page)).toBeVisible();await expect(page.locator('#mcp-catalog-panel')).toHaveCount(0);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));await expect(page.getByRole('button',{name:'Add MCP',exact:true})).toBeFocused();
 await addMcpVia(page,'From catalog');await expect(card(page)).toBeVisible();await page.getByRole('tab',{name:'MCPs',exact:true}).press('Home');await expect(page.locator('#mcp-catalog-panel')).toHaveCount(0);
 await page.getByRole('tab',{name:'MCPs',exact:true}).click();await expect(page.getByRole('table',{name:'MCPs',exact:true})).toBeVisible();await expect(page.locator('#mcp-catalog-panel')).toHaveCount(0);
});

test('read-only users can browse the catalog while both install and custom creation stay unavailable',async({page})=>{
 const api=await installMcpCatalog(page);api.api.host.permissions.manage=false;await page.goto('/configuration/tools?section=mcp-servers');
 await page.getByRole('button',{name:'Add MCP',exact:true}).click();await expect(page.getByRole('menuitem',{name:'Custom',exact:true})).toBeDisabled();
 await page.getByRole('menuitem',{name:'From catalog',exact:true}).click();await expect(card(page)).toBeVisible();await expect(install(page)).toBeDisabled();
 expect(api.calls.filter(call=>call.operation==='install-mcp-catalog')).toHaveLength(0);
});

test('entering the catalog resolves an existing custom draft before requesting providers',async({page})=>{
 const catalog=await installMcpCatalog(page),settings=await installMcpSettings(page,catalog.api);catalog.api.host.mcpCatalog=catalog.capabilities;
 await page.goto('/configuration/tools?section=mcp-servers');await addMcpVia(page,'Custom');await panel(page).getByLabel('Name',{exact:true}).fill('Keep this draft');
 const close=panel(page).getByRole('button',{name:'Close MCP settings',exact:true});
 await close.press('Enter');const decision=page.getByRole('alertdialog',{name:'Unsaved changes',exact:true});await expect(decision).toBeVisible();
 await expect(page.getByRole('region',{name:'MCP Catalog',exact:true})).toHaveCount(0);expect(catalog.calls).toHaveLength(0);
 await decision.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(panel(page).getByLabel('Name',{exact:true})).toHaveValue('Keep this draft');
 await close.press('Enter');await decision.getByRole('button',{name:'Discard changes',exact:true}).click();
 await addMcpWithKeyboard(page,'From catalog');
 await expect(card(page)).toBeVisible();await expect(panel(page)).toHaveCount(0);expect(settings.calls).toHaveLength(0);
});
