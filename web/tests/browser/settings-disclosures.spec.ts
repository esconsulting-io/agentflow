import { viewportWidths } from './viewport-lanes';
import { enterAgentEdit } from "./agent-edit-actions";
import {expect,test,type Locator,type Page} from '@playwright/test';
import {providerDrawer, installModelAccess,openModels,providers, keyMode} from './model-access-fixture';
import {installIntegrationSettings,integrationPanel,saveIntegration} from './integration-settings-fixture';
import {installMcpSettings,manage,panel as mcpPanel} from './mcp-settings-fixture';
import {installScope,scopeUrl} from './tools-scope-fixture';
import {installKnowledgeBases} from './knowledge-bases-fixture';

async function preview(page:Page){
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
}
async function collapsed(group:Locator,text:string|RegExp){
 await expect(group).toBeVisible();await expect(group).not.toHaveAttribute('open');
 await expect(group).toHaveAttribute('variant','section');await expect(group).toHaveAttribute('summary-width','full');
 await expect(group).toHaveAttribute('indicator-placement','trailing');await expect(group).toHaveAttribute('content-gap','--acorn-space-sm');
 await expect(group.locator(':scope > [slot="trailing"]')).toContainText(text);
 expect(await group.evaluate(e=>getComputedStyle(e.shadowRoot!.querySelector('summary')!).padding)).toBe('16px');
}
async function expanded(group:Locator){
 await group.locator('summary').first().press('Enter');await expect(group).toHaveAttribute('open');
 expect(await group.evaluate(e=>getComputedStyle(e.shadowRoot!.querySelector('.body')!).paddingBlockStart)).toBe('8px');
}

for(const width of viewportWidths([1440,390])){
 test(`settings/agent cards align headings and keep fields visible at ${width}px`,{ tag: '@viewport-matrix' }, async({page},testInfo)=>{
  await page.setViewportSize({width,height:1000});await preview(page);
  await page.goto('/configuration/agents/10000000-0000-4000-8000-000000000002/config');
  const form=page.locator('#agent-config-form');await expect(form.getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('Appointment Scheduler');
  await expect(form.locator('acorn-disclosure')).toHaveCount(0);
  await expect(form.locator('form')).toHaveCount(0);
  await expect.poll(()=>form.evaluate(element=>{
   const body=element.closest('acorn-main-content')!.getBoundingClientRect();
   const column=element.getBoundingClientRect();
   const title=element.closest('.agent-config-content')!.querySelector('h2')!.getBoundingClientRect();
   return {
    centered:Math.abs((column.left-body.left)-(body.right-column.right))<=1,
    titleInset:Math.round(title.left-column.left),
   };
  })).toEqual({centered:true,titleInset:0});
  const cards=form.locator('acorn-content-section[layout="stacked"][body-surface="framed"]');
  const sections=cards.filter({has:page.getByRole('heading',{name:/^(Identity|Model and behavior|Response and memory)$/})});
  await expect(sections).toHaveCount(3);
  await expect(cards.locator(':scope > [slot="description"]')).toHaveCount(0);
  for(const section of await sections.all()){
   await expect.poll(()=>section.evaluate(element=>{
    const body=element.shadowRoot!.querySelector('.body')!.getBoundingClientRect();
    const heading=element.querySelector('[slot="heading"] h3, [slot="heading"] h2')!.getBoundingClientRect();
    const box=element.querySelector('acorn-box')!;
    const boxRect=box.getBoundingClientRect();
    const inset=parseFloat(getComputedStyle(box).paddingInlineStart);
    return {
     headingGap:Math.round(body.top-heading.bottom),
     aligned:Math.abs(heading.left-boxRect.left-inset)<=1,
     inset,
    };
   })).toEqual({headingGap:16,aligned:true,inset:16});
  }
  const bodyGaps=await cards.evaluateAll(elements=>elements.slice(1).map((section,index)=>{
   const previousBody=elements[index].shadowRoot!.querySelector('.body')!.getBoundingClientRect();
   const heading=section.querySelector('[slot="heading"] h3, [slot="heading"] h2')!.getBoundingClientRect();
   return Math.round(heading.top-previousBody.bottom);
  }));
  expect(bodyGaps.every(gap=>gap===48)).toBe(true);
  const modelCard=sections.filter({has:page.getByRole('heading',{name:'Model and behavior',exact:true})});
  const modelRow=modelCard.locator('[data-acorn-configuration-field]').first();
  const modelGeometry=await modelRow.evaluate(element=>{
   const field=element.querySelector('acorn-form-field')!;
   const label=field.shadowRoot!.querySelector('.identity')!.getBoundingClientRect();
   const control=field.shadowRoot!.querySelector('.control')!.getBoundingClientRect();
   return {stacked:control.top>=label.bottom, trailing:control.left>label.left};
  });
  expect(modelGeometry).toEqual(width===1440?{stacked:false,trailing:true}:{stacked:true,trailing:false});
  const identityCard=sections.filter({has:page.getByRole('heading',{name:'Identity',exact:true})});
  const labelInsets=await identityCard.evaluate(element=>{
   const box=element.querySelector('acorn-box')!.getBoundingClientRect();
   const [first,second]=element.querySelectorAll('[data-acorn-configuration-field]');
   const firstLabel=first.querySelector('label')!.getBoundingClientRect();
   const secondLabel=second.querySelector('label')!.getBoundingClientRect();
   const separator=parseFloat(getComputedStyle(second).borderBlockStartWidth);
   const firstRow=first.getBoundingClientRect();
   const secondRow=second.getBoundingClientRect();
   const icon=element.querySelector('[data-agent-icon]')!;
   const iconRow=icon.getBoundingClientRect();
   const iconSeparator=parseFloat(getComputedStyle(icon).borderBlockStartWidth);
   return {
    inline:firstLabel.left-box.left,
    fromCardEdge:firstLabel.top-box.top,
    beforeDivider:secondRow.top-firstRow.bottom,
    afterDivider:secondLabel.top-secondRow.top-separator,
    beforeIconDivider:iconRow.top-secondRow.bottom,
    afterIconDivider:parseFloat(getComputedStyle(icon).paddingBlockStart),
    iconSeparator,
    toCardEdge:box.bottom-iconRow.bottom,
    separator,
   };
  });
  expect(labelInsets).toEqual({inline:16,fromCardEdge:16,beforeDivider:16,afterDivider:16,beforeIconDivider:16,afterIconDivider:16,iconSeparator:1,toCardEdge:16,separator:1});
  await expect(form.getByRole('button',{name:/^Model:/})).toContainText('Workspace default');
  await expect(form.getByRole('combobox',{name:'Verbosity',exact:true})).toHaveText('Balanced');
  await expect(page.getByRole('heading',{name:'Suggested starting prompts',exact:true})).toBeVisible();
  await expect(page.getByRole('heading',{name:'Agent relationships',exact:true})).toBeVisible();
  await enterAgentEdit(page);
  const name=form.getByRole('textbox',{name:'Name (required)',exact:true});await expect(name).toBeFocused();await name.fill('Updated scheduling draft');
  if(width===1440){
   await name.fill('');await page.getByRole('button',{name:'Save config',exact:true}).click();
   await expect(name).toBeFocused();await expect(name).toHaveAttribute('aria-invalid','true');
  }
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:testInfo.outputPath(`agent-config-cards-${width}.png`),animations:'disabled'});
 });
 test(`settings/Model Access groups the forms and provider tables in framed settings cards at ${width}px`,{ tag: '@viewport-matrix' }, async({page},testInfo)=>{
  await page.setViewportSize({width,height:1000});const api=await installModelAccess(page);api.config.mode='byo';await openModels(page);
  await expect(keyMode(page)).toHaveText('Bring your own keys');
  await expect(page.getByRole('heading',{name:'Model source',exact:true}).locator('xpath=ancestor::acorn-content-section[1]')).toHaveAttribute('layout','stacked');
  await expect(page.getByRole('region',{name:'Embedding settings',exact:true}).getByRole('button',{name:'Choose embedding model',exact:true})).toHaveText('Text Embedding 3 Small');
  await expect(page.getByRole('heading',{name:'Knowledge base models',exact:true}).locator('xpath=ancestor::acorn-content-section[1]')).toHaveAttribute('layout','stacked');
  await expect(providers(page).locator('tbody tr')).toHaveCount(5);
  await expect(page.getByRole('heading',{name:'Providers',exact:true}).locator('xpath=ancestor::acorn-content-section[1]')).toHaveAttribute('layout','stacked');
  await expect(page.getByRole('tablist',{name:'Model Access settings'})).toHaveCount(0);
  const settings=page.getByRole('region',{name:'Model Access settings',exact:true});
  const cards=settings.locator('acorn-content-section[body-surface="framed"] acorn-box > [data-acorn-settings-card]');
  await expect(settings.getByRole('heading')).toHaveText(['Model source','Knowledge base models','Providers','External Provider Keys']);
  await expect(cards).toHaveCount(4);
  for(const name of ['Model providers','External Provider Keys']){
   const table=cards.getByRole('table',{name,exact:true});
   await expect(table).toBeVisible();
   const missing=table.locator('td, [data-responsive-column-details]').filter({hasText:/^(?:Platform key: )?Missing$/}).first();
   await expect(missing).toBeVisible();
   expect(await missing.evaluate(element=>{const range=document.createRange();range.selectNodeContents(element);return range.getClientRects().length;})).toBe(1);
  }
  for(const name of ['Model source settings','Embedding settings']){
   const setting=settings.getByRole('region',{name,exact:true});
   await expect(setting.locator('acorn-disclosure')).toHaveCount(0);
   const card=setting.locator('acorn-content-section[body-surface="framed"] acorn-box > [data-acorn-settings-card]');
   await expect(card.getByRole('form')).toBeVisible();
   const heading=await setting.getByRole('heading').boundingBox();
   const form=await setting.getByRole('form').boundingBox();
   expect(form!.y).toBeGreaterThan(heading!.y+heading!.height);
   expect(Math.abs(form!.x-heading!.x)).toBeLessThanOrEqual(1);
  }
  const source=settings.getByRole('region',{name:'Model source settings',exact:true});
  const embedding=settings.getByRole('region',{name:'Embedding settings',exact:true});
  const rows = [
   {label:source.locator('label').filter({hasText:/^Key mode$/}),help:source.getByText(/^Choose which provider keys/),control:keyMode(page)},
   {label:embedding.locator('label').filter({hasText:/^Embedding model$/}),help:embedding.getByText(/^This model helps people/),control:embedding.getByRole('button',{name:'Choose embedding model',exact:true})},
  ];
  const labelStyles = await Promise.all(rows.map(({label})=>label.evaluate(element=>{
   const {fontFamily,fontSize,fontWeight,lineHeight,color}=getComputedStyle(element);
   return {fontFamily,fontSize,fontWeight,lineHeight,color};
  })));
  expect(labelStyles[0]).toEqual(labelStyles[1]);
  for (const {label,help,control} of rows) {
   await expect(label).toBeVisible();
   await expect(help).toBeVisible();
   const [labelBox, helpBox, controlBox] = await Promise.all([label.boundingBox(), help.boundingBox(), control.boundingBox()]);
   if (width===1440) {
    expect(controlBox!.x).toBeGreaterThan(labelBox!.x+labelBox!.width);
    expect(controlBox!.y).toBeLessThan(helpBox!.y+helpBox!.height);
   } else {
    expect(controlBox!.y).toBeGreaterThan(helpBox!.y+helpBox!.height);
   }
  }
  await page.screenshot({path:testInfo.outputPath(`model-access-${width}.png`),animations:'disabled'});
  await providers(page).getByRole('button',{name:'Open OpenAI',exact:true}).click();
  const drawer=providerDrawer(page);
  const drawerSettings=drawer.getByRole('region',{name:'Provider settings',exact:true});
  const credentials=drawerSettings.getByRole('region',{name:'Provider credentials',exact:true});
  const models=drawerSettings.getByRole('region',{name:'Allowed models',exact:true});
  await expect(drawer.locator('acorn-disclosure')).toHaveCount(0);
  await expect(drawerSettings.locator('acorn-content-section[body-surface="framed"] [data-acorn-settings-card]')).toHaveCount(2);
  await expect(credentials.getByRole('form')).toBeVisible();
  await expect(credentials.getByRole('button',{name:'Test Key',exact:true})).toBeVisible();
  await expect(models.getByRole('searchbox',{name:'Search models',exact:true})).toBeVisible();
  const modelTable=models.getByRole('table',{name:'Allowed models',exact:true});
  const showAll=models.getByRole('button',{name:'Show all columns for Allowed models',exact:true});
  if(width<768){await expect(modelTable.getByRole('columnheader')).toHaveText(['Model','Enabled']);await showAll.click();}
  else await expect(showAll).toHaveCount(0);
  await expect(modelTable.getByRole('columnheader')).toHaveText(['Model','Model ID','Enabled']);
  const alpha=modelTable.getByRole('row',{name:/Alpha chat/});
  await expect(alpha.getByRole('cell',{name:'chat-a',exact:true})).toBeVisible();
  await expect(alpha.getByRole('switch',{name:'Alpha chat enabled',exact:true})).toBeChecked();
  const key=credentials.getByLabel('API key',{exact:true});
  await expect(key).toHaveValue('');
  await key.fill('fixture-only-draft-secret');
  await expect(key).toHaveAttribute('type','password');
  await expect(drawer.getByRole('region',{name:'Provider changes',exact:true}).getByRole('button',{name:'Save',exact:true})).toBeInViewport();
  await expect(credentials).not.toContainText('fixture-only-draft-secret');
  await page.screenshot({path:testInfo.outputPath(`provider-settings-${width}.png`),animations:'disabled'});
  await key.fill('');
  await expect(drawer.getByRole('region',{name:'Provider changes',exact:true})).toHaveCount(0);
  expect(api.calls.every(call=>call.method==='GET')).toBe(true);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);

 });
 test(`settings/integration fields stay visible and validation retains focus at ${width}px`,{ tag: '@viewport-matrix' }, async({page},testInfo)=>{
  await page.setViewportSize({width,height:1000});await installIntegrationSettings(page);
  await page.goto('/configuration/tools?section=integrations');await page.getByRole('button',{name:'View Inventory API',exact:true}).click();
  const group=integrationPanel(page).getByRole('region',{name:'Connection settings',exact:true});
  await expect(group).toBeVisible();
  const url=integrationPanel(page).getByLabel('API URL (required)',{exact:true});await url.fill('http://invalid.example.invalid');
  await saveIntegration(page).click();
  await expect(url).toBeFocused();await expect(url).toHaveAttribute('aria-invalid','true');
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:testInfo.outputPath(`settings-rollout-integration-${width}.png`),animations:'disabled'});
 });
}

test('settings/MCP settings and credentials stay visible',async({page})=>{
 const api=await installMcpSettings(page);await(await manage(page)).click();
 const settings=mcpPanel(page).getByRole('region',{name:'Server settings',exact:true}),credentials=mcpPanel(page).getByRole('region',{name:'Organization credentials',exact:true});
 await expect(settings).toBeVisible();await expect(credentials).toBeVisible();
 await expect(mcpPanel(page).getByLabel('Display name (required)',{exact:true})).toHaveValue('Static connector');
 await expect(mcpPanel(page).getByLabel('Value 1',{exact:true}).first()).toHaveValue('');
 expect(api.calls).toHaveLength(0);
});

test('settings/knowledge-base options use compact disclosures and retain nested drafts',async({page})=>{
 await installKnowledgeBases(page);await page.goto('/context/knowledge-bases');await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();
 const panel=page.getByRole('dialog',{name:'Create Knowledge Base',exact:true});
 await panel.getByLabel('Source files',{exact:true}).setInputFiles({name:'guide.txt',mimeType:'text/plain',buffer:Buffer.from('Guide text')});
 async function compactCollapsed(group:Locator,text:string){
  await expect(group).toBeVisible();await expect(group).not.toHaveAttribute('open');
  await expect(group).toHaveAttribute('size','sm');await expect(group).toHaveAttribute('content-alignment','edge');
  await expect(group).toHaveAttribute('content-gap','--acorn-space-sm');
  await expect(group.locator(':scope > [slot="trailing"]')).toContainText(text);
 }
 const appearance=panel.locator('acorn-disclosure[label="Appearance settings"]'),advanced=panel.locator('acorn-disclosure[label="Ingestion and indexing settings"]');
 await compactCollapsed(appearance,'book · blue');await compactCollapsed(advanced,'1200 characters · pgvector');await expanded(advanced);
 const ingestion=panel.locator('acorn-disclosure[label="Ingestion"]');
 await compactCollapsed(ingestion,'1200 characters · pgvector');await compactCollapsed(panel.locator('acorn-disclosure[label="Enrichment"]'),'No enrichment');await compactCollapsed(panel.locator('acorn-disclosure[label="Multi-vector"]'),'Disabled');
 await expanded(ingestion);const chunk=panel.getByLabel('Chunk size (chars)',{exact:true});await chunk.fill('1600');
 await ingestion.locator('summary').click();await expect(ingestion.locator('[slot="trailing"]')).toHaveText('1600 characters · pgvector');
 await expanded(ingestion);await expect(chunk).toHaveValue('1600');
 await chunk.fill('10');await ingestion.locator('summary').click();
 await panel.getByRole('textbox',{name:'Name (required)',exact:true}).fill('Ingestion validation');await panel.getByRole('button',{name:'Create knowledge base',exact:true}).click();
 await expect(ingestion).toHaveAttribute('open');await expect(chunk).toBeFocused();
});


test('settings/platform provider access and chat models are visible in separate cards',async({page})=>{
 const api=await installModelAccess(page);
 await page.route('**/demo/model-access.json?operation=availability',async route=>{const body=route.request().postDataJSON();api.config.disabled_providers=[...body.disabled_providers];api.config.enabled_models=[...body.enabled_models];await route.fulfill({json:{config:api.inspect()}});});
 await openModels(page);
 await providers(page).getByRole('button',{name:'Open OpenAI',exact:true}).click();
 const drawer=providerDrawer(page);
 const settings=drawer.getByRole('region',{name:'Provider settings',exact:true});
 const access=settings.getByRole('region',{name:'Provider access',exact:true}).getByRole('switch',{name:'OpenAI platform access for all chat models',exact:true});
 const models=settings.getByRole('region',{name:'Platform chat models',exact:true});
 await expect(drawer.locator('acorn-disclosure')).toHaveCount(0);
 await expect(settings.locator('acorn-content-section[body-surface="framed"] [data-acorn-settings-card]')).toHaveCount(2);
 const [labelBox,switchBox]=await Promise.all([settings.getByText('Platform access for all chat models',{exact:true}).boundingBox(),access.boundingBox()]);
 expect(switchBox!.x).toBeGreaterThan(labelBox!.x);
 const search=models.getByRole('searchbox',{name:'Search models',exact:true});
 const table=models.getByRole('table',{name:'Platform chat models',exact:true});
 await expect(table.getByRole('columnheader')).toHaveText(['Model','Model ID','Enabled']);
 await search.fill('chat-a');
 await expect(table.getByRole('rowheader')).toHaveText(['Alpha chat']);
 await search.fill('');
 const model=table.getByRole('row',{name:/Alpha chat/}).getByRole('switch',{name:'Alpha chat enabled',exact:true});
 await expect(model).toBeChecked();
 await access.uncheck();
 await expect(model).not.toBeChecked();
 await expect(model).toBeDisabled();
 await expect.poll(()=>api.config.disabled_providers).toContain('openai');
});

test('settings/scoped availability stays visible and preserves confirmation behavior',async({page})=>{
 const api=await installScope(page,{override:true});await page.goto(scopeUrl);
 const group=page.getByRole('region',{name:/^Availability at /});await expect(group).toBeVisible();
 const control=group.getByRole('switch',{name:'lookup_account availability',exact:true});await control.click();
 const confirm=page.getByRole('alertdialog');await expect(confirm).toContainText('Account A');
 expect(api.calls.filter(call=>call.operation==='save-leaf-binding')).toHaveLength(0);
 await confirm.getByRole('button',{name:'Confirm change',exact:true}).click();await expect(control).not.toBeChecked();
});

test('settings/agent instructions open for editing and retain drafts between previews',async({page})=>{
 await preview(page);await page.goto('/configuration/agents/10000000-0000-4000-8000-000000000002/instructions');
 const full=page.getByRole('tab',{name:'Full Preview',exact:true}),blocks=page.getByRole('tab',{name:'Block Preview',exact:true});
 await expect(full).toHaveAttribute('aria-selected','true');
 await expect(page.getByRole('group',{name:'Published prompt',exact:true})).toBeVisible();
 await enterAgentEdit(page);await expect(blocks).toHaveAttribute('aria-selected','true');
 const field=page.getByRole('textbox',{name:'Agent instructions',exact:true});await expect(field).toBeFocused();
 await field.fill('Confirm the timezone.');await full.click();
 await expect(page.getByText('The published prompt doesn’t include unsaved changes.')).toBeVisible();
 await blocks.click();await expect(field).toHaveValue('Confirm the timezone.');
});
