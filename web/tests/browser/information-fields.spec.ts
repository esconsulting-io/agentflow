import { agentModelPicker, chooseAgentModelSetting, modelSelectionLabel, openAgentModelMenu } from "./agent-create-edit/helpers";
import { enterAgentEdit } from "./agent-edit-actions";
import {readFile} from 'node:fs/promises';
import {test,expect} from '@playwright/test';
import type {Page} from '@playwright/test';
import type {InformationListElement} from '@esconsulting-io/acorn-ui-elements';
import {installMcpSettings,manage,panel,openMcpSettings} from './mcp-settings-fixture';

const fixture=JSON.parse(await readFile(new URL('../../public/demo/agents.json',import.meta.url),'utf8'));
const id='10000000-0000-4000-8000-000000000002',path=`/configuration/agents/${id}/config`;
async function open(page:Page){await page.goto(path);await expect(page.getByRole('heading',{name:'Identity',exact:true})).toBeVisible();}
test.beforeEach(async({page})=>{
  await page.setViewportSize({width:1440,height:1000});
  await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
});

test('information fields edit immediately, save confirmed values and clear only the current draft',async({page})=>{
  await open(page);const name=page.getByRole('textbox',{name:'Name',exact:true}),verbosity=page.getByRole('combobox',{name:'Verbosity',exact:true});
  await expect(name).toBeEditable();await expect(page.getByRole('button',{name:'Edit agent',exact:true})).toHaveCount(0);await expect(page.getByRole('button',{name:'Save config',exact:true})).toHaveCount(0);
  await expect(name).toHaveCSS('font-size','14px');await expect(page.locator('#agent-config-form acorn-form-field[label="Name"] label')).toHaveCSS('font-size','14px');await expect(page.locator('#agent-config-form [data-acorn-field-icon] svg')).toHaveCount(0);
  await name.fill('Scheduling assistant');await verbosity.click();await page.getByRole('option',{name:'Detailed',exact:true}).click();await expect(name).toHaveValue('Scheduling assistant');await page.getByRole('button',{name:'Save config',exact:true}).click();await expect(page.getByRole('button',{name:'Save config',exact:true})).toHaveCount(0);await expect(name).toHaveValue('Scheduling assistant');await expect(verbosity).toHaveText('Detailed');await expect(name).toBeFocused();
  await name.fill('Temporary draft');await page.getByRole('button',{name:'Clear',exact:true}).click();await expect(name).toHaveValue('Scheduling assistant');await expect(name).toBeFocused();await expect(page.getByRole('button',{name:'Clear',exact:true})).toHaveCount(0);
  await page.getByRole('navigation',{name:'Agent sections'}).getByRole('link',{name:/^Instructions/}).click();await enterAgentEdit(page);await page.getByRole('navigation',{name:'Agent sections'}).getByRole('link',{name:'Agent Settings',exact:true}).click();await expect(name).toHaveValue('Scheduling assistant');
  await chooseAgentModelSetting(page,"Model","Fast model");
  const selection=modelSelectionLabel(agentModelPicker(page));
  await expect(selection).toHaveText("Fast model");
  await page.getByRole('button',{name:'Save config',exact:true}).click();
  await expect(page.getByRole('button',{name:'Save config',exact:true})).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Clear',exact:true})).toHaveCount(0);
  await expect(selection).toHaveText("Fast model");
});

test('direct edits retain the unsaved navigation guard, validation and read-only permissions',async({page})=>{
  await open(page);const name=page.getByRole('textbox',{name:'Name',exact:true});await name.fill('');await page.getByRole('button',{name:'Save config',exact:true}).click();await expect(name).toHaveAttribute('aria-invalid','true');await name.fill('Unsaved assistant');
  await page.getByRole('link',{name:'Back to agents',exact:true}).click();
  const decision=page.getByRole('dialog',{name:'Unsaved changes',exact:true});
  await decision.getByRole('button',{name:'Close dialog',exact:true}).click();
  await expect(name).toHaveValue('Unsaved assistant');
  await page.getByRole('link',{name:'Back to agents',exact:true}).click();await page.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(page).toHaveURL(/\/configuration\/agents$/);
  const viewer=structuredClone(fixture);viewer.agents.forEach((agent:{editable:boolean})=>agent.editable=false);await page.route('**/demo/agents.json?*',route=>route.fulfill({json:viewer}));await open(page);await expect(page.getByRole('textbox',{name:'Name',exact:true})).toHaveAttribute('readonly','');await expect(page.getByRole('button',{name:'Save config',exact:true})).toHaveCount(0);await expect(page.getByRole('textbox',{name:'Name',exact:true})).toHaveValue('Appointment Scheduler');
});

test('long text scrolls at 200px and dropdown menus remain bounded at narrow widths',{ tag: '@responsive-only' }, async({page})=>{
  const data=structuredClone(fixture);data.details[id].config.description=('Investigate customer support requests, preserve the context, and explain the next useful step.\n\n').repeat(40);await page.route('**/demo/agents.json?*',route=>route.fulfill({json:data}));await open(page);
  const description=page.getByRole('textbox',{name:'Description',exact:true});expect((await description.boundingBox())!.height).toBeLessThanOrEqual(200);expect(await description.evaluate(node=>node.scrollHeight>node.clientHeight)).toBe(true);await expect(page.getByRole('button',{name:'Show more',exact:true})).toHaveCount(0);
  const fade=page.locator('acorn-form-field[label="Description"] [data-acorn-editor-fade]');await expect(fade).toBeVisible();await expect(fade).toHaveCSS('pointer-events','none');
  await description.evaluate(node=>{node.scrollTop=node.scrollHeight;node.dispatchEvent(new Event('scroll'));});await expect(fade).toBeHidden();await description.fill('A short description.');await expect(fade).toBeHidden();
  await page.getByRole('button',{name:'Clear',exact:true}).click();await expect(description).toHaveValue(data.details[id].config.description);await expect(fade).toBeVisible();
  const model=agentModelPicker(page);
  const menu=page.getByRole('menu',{name:'Model',exact:true});
  await openAgentModelMenu(page,"Model");
  await expect(menu).toBeVisible();
  await page.keyboard.press('Escape');
  if (await model.getAttribute('aria-expanded') === 'true') await page.keyboard.press('Escape');
  await page.setViewportSize({width:390,height:844});
  await openAgentModelMenu(page,"Model");
  await expect.poll(async()=>{const bounds=(await menu.boundingBox())!;return bounds.width<=374&&bounds.x>=0&&bounds.x+bounds.width<=390;}).toBe(true);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test('Config fields use inset focus outlines and gray dropdown interaction colors', async ({ page }) => {
  await open(page);
  const name = page.getByRole('textbox', { name: 'Name', exact: true });
  const description = page.getByRole('textbox', { name: 'Description', exact: true });
  const children = page.getByRole('textbox', { name: 'Child agents', exact: true });
  const help = page.getByText('Shown when people choose this agent.', { exact: true });
  const model = agentModelPicker(page);

  for (const { theme, secondary, highlight, pressed, focus } of [
    { theme: 'light', secondary: 'rgb(112, 112, 112)', highlight: 'rgb(240, 240, 240)', pressed: 'rgb(229, 229, 229)', focus: 'rgb(37, 99, 235)' },
    { theme: 'dark', secondary: 'rgb(163, 163, 163)', highlight: 'rgb(50, 50, 50)', pressed: 'rgb(64, 64, 64)', focus: 'rgb(107, 151, 255)' },
  ]) {
    await page.locator('html').evaluate((node, value) => { node.dataset.theme = value; }, theme);
    await expect(help).toHaveCSS('color', secondary);
    await name.click();
    await expect(name).toHaveCSS('outline-color', focus);
    await name.press('Tab');
    await expect(description).toBeFocused();
    await expect(description).toHaveCSS('outline-width', '2px');
    await expect(description).toHaveCSS('outline-offset', '-2px');
    await expect(description).toHaveCSS('outline-color', focus);
    await description.press('Shift+Tab');
    await expect(name).toBeFocused();
    await expect(name).toHaveCSS('outline-width', '2px');
    await expect(name).toHaveCSS('outline-offset', '-2px');
    await expect(children).toHaveAttribute('readonly', '');
    await children.click();
    await expect(children).toBeFocused();
    await expect(children).toHaveCSS('outline-offset', '-2px');
    await expect(children).toHaveCSS('outline-color', focus);
    await model.hover();
    await page.mouse.down();
    try {
      await expect(model).toHaveCSS('background-color', pressed);
    } finally {
      await page.mouse.up();
    }
    await expect(model).toHaveAttribute('aria-expanded', 'true');
    await expect(model).toHaveCSS('background-color', highlight);
    await page.keyboard.press('Escape');
    await openAgentModelMenu(page, "Model");
    const menu = page.getByRole('menu', {name:'Model',exact:true});
    await expect(menu.getByRole('menuitemradio').first()).toBeVisible();
    const search = page.getByRole('searchbox', {name:'Search models',exact:true});
    await search.focus();
    await search.press('ArrowDown');
    await expect(menu.locator('[role="menuitemradio"][data-highlighted]')).toHaveCSS('background-color', highlight);
    const pointerOption = menu.getByRole('menuitemradio').last();
    await pointerOption.hover();
    await expect(pointerOption).toHaveCSS('background-color', highlight);
    await page.keyboard.press('Escape');
    if (await model.getAttribute('aria-expanded') === 'true') await page.keyboard.press('Escape');
    await expect(model).toBeFocused();
    await expect(model).toHaveCSS('outline-offset', '-2px');
    await expect(model).toHaveCSS('outline-color', focus);
  }
});

test('MCP facts share 14px typography and value presets while saved settings retain their commit flow',async({page})=>{
  const service=await installMcpSettings(page);await(await manage(page)).click();const root=panel(page),information=root.locator('acorn-information-list').first();await expect(information).toContainText('Server ID');await expect(information.locator('dt').first()).toHaveCSS('font-size','14px');await expect(information.locator('dd').first()).toHaveCSS('font-size','14px');
  for(const width of ['small','fit-content','full'] as const){await information.evaluate((node,width)=>(node as InformationListElement).valueWidth=width,width);if(width==='small')await expect(information.locator('dd').first()).toHaveCSS('inline-size','128px');expect(await information.locator('dt').first().evaluate(node=>!!node.textContent?.includes('Server ID'))).toBe(true);}
  await openMcpSettings(page);const displayName=root.getByRole('textbox',{name:'Display name',exact:true});await expect(displayName).toBeEditable();await expect(displayName).toHaveCSS('font-size','14px');await displayName.fill('Renamed connector');await root.getByRole('button',{name:'Save',exact:true}).click();await expect.poll(()=>service.servers.get('static-server')?.display_name).toBe('Renamed connector');await expect(root.getByRole('button',{name:'Save',exact:true})).toHaveCount(0);await expect(displayName).toHaveValue('Renamed connector');
});
