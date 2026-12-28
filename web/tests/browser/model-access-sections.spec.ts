import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import type {Page} from '@playwright/test';
import {providerDrawer, installModelAccess,openModels,providers, keyMode, chooseKeyMode} from './model-access-fixture';
import {modelAccessDeferred} from '../fixtures/model-access-api';
import { clickSettledClose } from './drawer-actions';

const source=(page:Page)=>page.getByRole('region',{name:'Model source settings',exact:true});
const embedding=(page:Page)=>page.getByRole('region',{name:'Embedding settings',exact:true});
const sourceForm=(page:Page)=>page.getByRole('form',{name:'Model credential source',exact:true});
const embeddingForm=(page:Page)=>page.getByRole('form',{name:'Knowledge base embedding',exact:true});
const picker=(page:Page)=>embedding(page).getByRole('button',{name:'Choose embedding model',exact:true});
const footer=(page:Page)=>page.getByRole('region',{name:'Model Access changes',exact:true});
const saveSettings=(page:Page)=>footer(page).getByRole('button',{name:'Save settings',exact:true});
const clearSettings=(page:Page)=>footer(page).getByRole('button',{name:'Discard edits',exact:true});
const writes=(api:Awaited<ReturnType<typeof installModelAccess>>)=>api.calls.filter(call=>call.method!=='GET');

async function setup(page:Page){
 const api=await installModelAccess(page),service={outcome:'ok',before:async(_operation:string)=>{},outcomeFor:(_operation:string):string=>service.outcome};
 await page.route('**/demo/model-access.json?operation=*',async route=>{
  const operation=new URL(route.request().url()).searchParams.get('operation')!,body=route.request().postDataJSON();
  api.calls.push({view:operation,method:route.request().method(),body});await service.before(operation);
  const outcome=service.outcomeFor(operation);
  if(outcome==='rejected'){await route.fulfill({status:422,body:'Explicit fixture rejection'});return;}
  if(operation==='source')api.config.mode=body.mode;
  if(operation==='embedding')api.config.enabled_embedding_models=[...body.enabled_embedding_models];
  await route.fulfill(outcome==='lost-after'?{status:503,body:'Explicit fixture lost acknowledgement'}:{json:{config:api.inspect()}});
 });
 await openModels(page);await expect(providers(page)).toBeVisible();return{api,service};
}
async function chooseLarge(page:Page){await picker(page).click();await page.getByRole('option',{name:'Text Embedding 3 Large',exact:true}).click();}

for(const width of viewportWidths([1600,390]))test(`model settings share a page footer and clear both drafts at ${width}px`,{ tag: '@viewport-matrix' }, async({page},testInfo)=>{
 await page.setViewportSize({width,height:1000});const{api}=await setup(page);
 await expect(keyMode(page)).toHaveText('Platform keys');
 await expect(picker(page)).toHaveText('Text Embedding 3 Small');
 await expect(source(page).getByRole('combobox')).toHaveCount(1);
 await expect(source(page).locator('acorn-disclosure')).toHaveCount(0);
 await expect(embedding(page).locator('acorn-disclosure')).toHaveCount(0);
 await expect(keyMode(page)).toBeEnabled();
 await expect(keyMode(page)).toHaveAttribute('data-acorn-control-size', 'md');
 await expect(source(page).getByRole('definition')).toHaveCount(0);
 await chooseKeyMode(page,'Bring your own keys');
 await expect(keyMode(page)).toHaveText('Bring your own keys');
 await expect(providers(page).getByRole('columnheader',{name:'Sort by Key'})).toBeVisible();
 await clearSettings(page).click();
 await expect(sourceForm(page)).toBeFocused();
 await expect(keyMode(page)).toHaveText('Platform keys');
 await expect(providers(page).getByRole('columnheader',{name:'Sort by Access'})).toBeVisible();
 await expect(picker(page)).toBeEnabled();await chooseLarge(page);
 await expect(picker(page)).toHaveCSS('min-block-size', '36px');
 await expect(picker(page)).toHaveText('Text Embedding 3 Large');
 await clearSettings(page).click();
 await expect(embeddingForm(page)).toBeFocused();
 await expect(picker(page)).toHaveText('Text Embedding 3 Small');
 await expect(picker(page)).toBeEnabled();expect(writes(api)).toHaveLength(0);
 await chooseKeyMode(page,'Bring your own keys');
 await chooseLarge(page);
 await expect(footer(page)).toBeInViewport();
 await expect(page.getByText('There are unsaved changes',{exact:true})).toHaveCount(1);
 for(const card of [source(page),embedding(page)]){
  await expect(card.getByRole('button',{name:/^(Discard edits|Save settings)$/})).toHaveCount(0);
 }
 const [footerBox,bodyBox]=await Promise.all([footer(page).boundingBox(),page.locator('.settings-form-body').boundingBox()]);
 expect(footerBox!.y).toBeGreaterThanOrEqual(bodyBox!.y+bodyBox!.height);
 await page.screenshot({path:testInfo.outputPath(`model-access-footer-${width}.png`),animations:'disabled'});
 await clearSettings(page).click();
 await expect(footer(page)).toHaveCount(0);
 await expect(keyMode(page)).toHaveText('Platform keys');
 await expect(picker(page)).toHaveText('Text Embedding 3 Small');
 expect(writes(api)).toHaveLength(0);
 await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth>innerWidth)).toBe(false);
});

test('the page save retries only the remaining draft after a partial save',async({page})=>{
 const{api,service}=await setup(page);
 service.outcomeFor=operation=>operation==='embedding'?'rejected':'ok';
 await chooseKeyMode(page,'Bring your own keys');
 await chooseLarge(page);
 await saveSettings(page).click();

 await expect(embedding(page).getByRole('alert')).toContainText('Couldn’t save embedding model.');
 await expect(footer(page)).toContainText('Model source saved. The embedding model has unsaved changes.');
 await expect(picker(page)).toHaveText('Text Embedding 3 Large');
 expect(writes(api).map(call=>call.view)).toEqual(['source','embedding']);
 expect(api.inspect().mode).toBe('byo');
 expect(api.inspect().enabled_embedding_models).toEqual(['openai/text-embedding-3-small']);

 service.outcomeFor=()=> 'ok';
 await saveSettings(page).click();
 await expect(footer(page)).toHaveCount(0);
 expect(writes(api).map(call=>call.view)).toEqual(['source','embedding','embedding']);
 expect(api.inspect().enabled_embedding_models).toEqual(['openai/text-embedding-3-large']);
});

test('confirmed source and embedding saves leave fields editable and restore focus',async({page})=>{
 const{api}=await setup(page);
 await chooseKeyMode(page,'Bring your own keys');
 await saveSettings(page).click();
 await expect(keyMode(page)).toHaveText('Bring your own keys');
 await expect(sourceForm(page)).toBeFocused();
 await expect(source(page).getByRole('combobox')).toHaveCount(1);
 await expect(source(page).getByRole('status')).toHaveCSS('clip-path','inset(50%)');
 await chooseLarge(page);await saveSettings(page).click();
 await expect(picker(page)).toHaveText('Text Embedding 3 Large');
 await expect(embeddingForm(page)).toBeFocused();
 await expect(embedding(page).getByRole('status').filter({hasText:'Embedding model saved.'})).toHaveCSS('clip-path','inset(50%)');
 await expect(picker(page)).toBeEnabled();expect(api.config.mode).toBe('byo');
 expect(api.config.enabled_embedding_models).toEqual(['openai/text-embedding-3-large']);expect(writes(api).map(call=>call.view)).toEqual(['source','embedding']);
});

for(const setting of ['source','embedding'] as const)for(const outcome of ['rejected','lost-after'])test(`${setting} ${outcome} save keeps its editor visible and retains the correct recovery`,async({page})=>{
 const{api,service}=await setup(page),pending=modelAccessDeferred();service.outcome=outcome;service.before=()=>pending.promise;
 const region=setting==='source'?source(page):embedding(page);
 if(setting==='source'){await chooseKeyMode(page,'Bring your own keys');}
 else{await chooseLarge(page);}
 const save=saveSettings(page);
 await save.click();await expect(save).toBeDisabled();await expect(clearSettings(page)).toBeDisabled();
 await expect(region).toBeVisible();pending.resolve();
 await expect(region.getByRole('alert')).toBeVisible();expect(writes(api)).toHaveLength(1);
 if(outcome==='rejected'){
  await expect(save).toBeEnabled();await clearSettings(page).click();
  if(setting==='source')await expect(keyMode(page)).toHaveText('Platform keys');else await expect(picker(page)).toHaveText('Text Embedding 3 Small');
 }else{
  await expect(save).toBeDisabled();await expect(clearSettings(page)).toBeDisabled();
  await region.getByRole('button',{name:setting==='source'?'Check saved state':'Check saved embedding',exact:true}).click();
  await expect(region.getByRole('alert')).toHaveCount(0);
  if(setting==='source')await expect(keyMode(page)).toHaveText('Bring your own keys');else await expect(picker(page)).toHaveText('Text Embedding 3 Large');
  await expect(setting==='source'?sourceForm(page):embeddingForm(page)).toBeFocused();
 }
 expect(writes(api)).toHaveLength(1);
});

test('closing provider details restores the selected row focus',async({page})=>{
 await page.setViewportSize({width:1600,height:1000});await setup(page);
 const trigger=providers(page).getByRole('button',{name:'Open OpenAI',exact:true});await trigger.click();
 await expect(providers(page)).toHaveCount(0);
 await clickSettledClose(page.getByRole('button',{name:'Close provider details',exact:true}));
 await expect(providers(page)).toBeVisible();await expect(trigger).toBeFocused();
});

test('discarding a provider draft preserves the source draft and restores row focus',async({page})=>{
 await page.setViewportSize({width:1600,height:1000});const{api}=await setup(page);
 await chooseKeyMode(page,'Bring your own keys');
 const trigger=providers(page).getByRole('button',{name:'Open OpenAI',exact:true});await trigger.click();
 const key=page.getByLabel('API key',{exact:true});await key.fill('fixture-only-source-cancel');
 const close=providerDrawer(page).getByRole('button',{name:'Close provider details',exact:true});
 await clickSettledClose(close);
 const decision=page.getByRole('alertdialog',{name:'Unsaved provider changes',exact:true});
 await decision.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(key).toHaveValue('fixture-only-source-cancel');
 await expect(keyMode(page,true)).toHaveText('Bring your own keys');
 await clickSettledClose(close);
 await decision.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(providerDrawer(page)).toHaveCount(0);await expect(trigger).toBeFocused();
 await expect(keyMode(page)).toHaveText('Bring your own keys');
 await clearSettings(page).click();
 await expect(keyMode(page)).toHaveText('Platform keys');await expect(sourceForm(page)).toBeFocused();
 expect(writes(api)).toHaveLength(0);
});

for(const outcome of ['confirmed','unconfirmed'] as const)test(`credential card shows ${outcome} replacement outcomes without exposing secrets`,async({page})=>{
 const api=await installModelAccess(page);api.config.mode='byo';
 await page.route('**/demo/model-access.json?operation=provider-save',async route=>{
  const body=route.request().postDataJSON(),previous=api.config.configurations.find(record=>record.provider===body.provider)!;
  const saved={...previous,has_custom_key:true,key_last_four:'NEXT',allowed_models:[...body.allowed_models]};
  api.config.configurations=api.config.configurations.map(record=>record.provider===saved.provider?saved:record);
  await route.fulfill(outcome==='confirmed'?{json:{provider:saved}}:{status:503,body:'Explicit lost save acknowledgement'});
 });
 await openModels(page);await providers(page).getByRole('button',{name:'Open OpenAI',exact:true}).click();
 const panel=providerDrawer(page),credentials=panel.getByRole('region',{name:'Provider credentials',exact:true});
 const key=credentials.getByLabel('API key',{exact:true});
 await expect(key).toHaveValue('');
 await key.fill('fixture-only-replacement-secret');
 await expect(key).toHaveAttribute('type','password');
 const save=panel.getByRole('region',{name:'Provider changes',exact:true}).getByRole('button',{name:'Save',exact:true});await save.click();
 if(outcome==='confirmed'){
  await expect(panel.getByRole('status').filter({hasText:'Provider saved.'})).toBeVisible();
  await expect(credentials.getByText('Key ending in NEXT',{exact:true})).toBeVisible();
  await expect(key).toHaveValue('');
  await expect(save).toHaveCount(0);
 }else{
  await expect(panel.getByRole('alert')).toContainText('Couldn’t confirm provider save');
  const check=panel.getByRole('button',{name:'Check saved provider',exact:true});
  await expect(check).toBeFocused();
  await expect(check).toBeInViewport();
  await expect(key).toBeDisabled();
  await expect(save).toBeDisabled();
 }
 await expect(credentials).not.toContainText('fixture-only-replacement-secret');
});
