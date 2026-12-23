import { viewportWidths } from './viewport-lanes';
import {expect,test,type Page} from '@playwright/test';
import {providerDrawer, installModelAccess,providers,openModels, keyMode} from './model-access-fixture';
import {modelAccessDeferred,modelOption} from '../fixtures/model-access-api';
import { clickSettledClose } from './drawer-actions';
type Api=Awaited<ReturnType<typeof installModelAccess>>;
const picker=(p:Page)=>p.locator('acorn-model-picker').getByRole('button',{name:'Choose embedding model',exact:true}),save=(p:Page)=>p.getByRole('button',{name:'Save settings',exact:true}),search=(p:Page)=>p.getByRole('combobox',{name:'Search embedding models',exact:true});
const small='Text Embedding 3 Small',large='Text Embedding 3 Large';
const writes=(api:Api)=>api.calls.filter(c=>c.view==='embedding');
async function setup(page:Page,prepare?:(api:Api)=>void){const api=await installModelAccess(page);prepare?.(api);const service={reject:false,before:async()=>{},after:()=>{}};await page.route('**/demo/model-access.json?operation=embedding',async route=>{const body=route.request().postDataJSON();api.calls.push({view:'embedding',method:route.request().method(),body});await service.before();if(service.reject){await route.fulfill({status:422,body:'Unsafe fictitious embedding failure'});return;}api.config.enabled_embedding_models=[...body.enabled_embedding_models];service.after();await route.fulfill({json:{config:api.inspect()}});});await openModels(page);await expect(providers(page)).toBeVisible();await expect(picker(page)).toBeVisible();return{api,service};}
async function choose(page:Page,label:string){await picker(page).click();await expect(search(page)).toBeFocused();await page.getByRole('option',{name:label,exact:true}).click();await expect(picker(page)).toContainText(label);}
test('local/model.embedding.hydrate',async({page})=>{const{api}=await setup(page);await expect(picker(page)).toContainText(small);await expect(save(page)).toHaveCount(0);expect(writes(api)).toHaveLength(0);api.config.enabled_embedding_models=[];await page.reload();await expect(picker(page)).toContainText(small);await expect(save(page)).toHaveCount(0);expect(writes(api)).toHaveLength(0);await expect(page.getByRole('button',{name:/Save.*(?:Helper|Reflection|Chat)/})).toHaveCount(0);});
test('local/model.embedding.draft',async({page})=>{const{api}=await setup(page),before=api.inspect();await choose(page,large);await expect(save(page)).toBeEnabled();expect(api.inspect()).toEqual(before);await choose(page,small);await expect(save(page)).toHaveCount(0);expect(writes(api)).toHaveLength(0);});
test('local/model.embedding.options',async({page})=>{const{api}=await setup(page,a=>{a.catalog.agentflow_catalog_models.find(m=>m.id.endsWith('3-small'))!.available=false;a.catalog.agentflow_catalog_models.push({...modelOption('google/embedding-tenant','google','embedding','Tenant credential embedding'),provider_accessible:false});a.catalog.agentflow_catalog_models.push({...modelOption('google/embedding-hidden','google','embedding','Hidden embedding'),available:false});});await expect(picker(page)).toContainText(small);await expect(page.getByText('Selected embedding model is unavailable. Choose an available embedding model before saving.',{exact:true})).toBeVisible();await picker(page).click();await expect(page.getByRole('option',{name:large,exact:true})).toBeVisible();await expect(page.getByRole('option',{name:small,exact:true})).toHaveCount(0);await expect(page.getByRole('option',{name:'Hidden embedding',exact:true})).toHaveCount(0);await expect(page.getByRole('option',{name:'Tenant credential embedding',exact:true})).toBeVisible();await expect(page.getByRole('option',{name:'Alpha chat',exact:true})).toHaveCount(0);await page.keyboard.press('Escape');api.catalog.agentflow_catalog_models=api.catalog.agentflow_catalog_models.filter(m=>m.category!=='embedding');await page.reload();await expect(page.getByText('No supported embedding models available.',{exact:true})).toBeVisible();await expect(picker(page)).toBeDisabled();await expect(save(page)).toHaveCount(0);});
test('local/model.defaults.save',async({page})=>{const{api,service}=await setup(page),pending=modelAccessDeferred(),before=api.inspect();service.before=()=>pending.promise;await choose(page,large);await save(page).focus();await page.keyboard.press('Enter');await expect(page.getByText('Saving embedding model…',{exact:true})).toBeVisible();await expect(save(page)).toBeDisabled();await expect(picker(page)).toBeDisabled();await page.keyboard.press('Enter');expect(writes(api)).toHaveLength(1);pending.resolve();await expect(page.getByText('Embedding model saved.',{exact:true})).toBeVisible();await expect(save(page)).toHaveCount(0);await expect(page.getByRole('form',{name:'Knowledge base embedding',exact:true})).toBeFocused();expect(api.inspect().enabled_embedding_models).toEqual(['openai/text-embedding-3-large']);expect(writes(api)[0].body).toEqual({enabled_embedding_models:['openai/text-embedding-3-large']});const after=api.inspect();after.enabled_embedding_models=before.enabled_embedding_models;expect(after).toEqual(before);});
test('local/model.embedding.save-error', async ({page}) => {
 const {api, service} = await setup(page);
 service.reject = true;
 await choose(page, large);
 await save(page).click();

 const error = page.locator('acorn-inline-alert').filter({hasText:'Couldn’t save embedding model.'});
 const retry = save(page);
 await expect(error).toBeVisible();
 await expect(error.getByRole('button')).toHaveCount(0);
 await expect(page.getByRole('form',{name:'Knowledge base embedding',exact:true})).toBeFocused();
 await expect(save(page)).toHaveCount(1);
 await expect(picker(page)).toContainText(large);
 await expect(page.locator('body')).not.toContainText('Unsafe fictitious embedding failure');
 expect(api.inspect().enabled_embedding_models).toEqual(['openai/text-embedding-3-small']);

 const pending = modelAccessDeferred();
 service.reject = false;
 service.before = () => pending.promise;
 await retry.press('Enter');
 await expect(retry).toBeDisabled();
 await expect(save(page)).toHaveCount(1);
 pending.resolve();
 await expect(error).toHaveCount(0);
 await expect(page.getByText('Embedding model saved.',{exact:true})).toBeVisible();
 await expect(page.getByRole('form',{name:'Knowledge base embedding',exact:true})).toBeFocused();
 expect(writes(api).map(call => call.body)).toEqual([
  {enabled_embedding_models:['openai/text-embedding-3-large']},
  {enabled_embedding_models:['openai/text-embedding-3-large']},
 ]);
});
test('local/model.embedding.invalid-selection', async ({page}) => {
 const { api } = await setup(page, fixture => {
  fixture.config.mode = 'byo';
  fixture.config.configurations.push({uuid:'fixture-bedrock-a',provider:'bedrock',provider_type:'llm',has_custom_key:true,allowed_models:['bedrock/claude-a'],key_last_four:'FAKE',auth_mode:'api_key',aws_region:'us-east-1',is_active:true});
 });
 await choose(page, large);
 api.catalog.byo_credential_models = api.catalog.byo_credential_models.filter(model => model.id !== 'openai/text-embedding-3-large');
 await page.route('**/demo/model-access.json?operation=discover', route => route.fulfill({json:{catalog:api.read('catalog')}}));
 await providers(page).getByRole('button', {name:'Open Amazon Bedrock',exact:true}).click();
 await providerDrawer(page).getByRole('button', {name:'Discover models',exact:true}).click();
 await expect(page.getByText('Bedrock models discovered.', {exact:true})).toBeVisible();
 await clickSettledClose(page.getByRole('button', {name:'Close provider details',exact:true}));
 const help = 'This model helps people in your organization find relevant knowledge base content, even when their searches use different words.';
 const message = 'Selected embedding model is unavailable. Choose an available embedding model before saving.';
 const warning = page.getByText(message, {exact:true});
 await expect(picker(page)).toContainText('openai/text-embedding-3-large');
 await expect(warning).toBeVisible();
 await expect(picker(page)).toHaveAccessibleDescription(`${help} ${message}`);
 await expect(save(page)).toBeDisabled();
 expect(writes(api)).toHaveLength(0);
 await choose(page, small);
 await expect(warning).toHaveCount(0);
 await expect(picker(page)).toHaveAccessibleDescription(help);
 await expect(save(page)).toHaveCount(0);
});
test('local/model.embedding.picker-search',async({page})=>{const{api}=await setup(page);await picker(page).click();await expect(search(page)).toBeFocused();await search(page).fill('  LARGE  ');await expect(page.getByRole('option',{name:large,exact:true})).toBeVisible();await expect(page.getByRole('option',{name:small,exact:true})).toHaveCount(0);await search(page).fill('no such model');await expect(page.getByRole('dialog',{name:'Search embedding models',exact:true}).getByText('No models found',{exact:true})).toBeVisible();await search(page).fill('');await expect(page.getByRole('option')).toHaveCount(2);await page.keyboard.press('Escape');await picker(page).click();await expect(search(page)).toHaveValue('');expect(writes(api)).toHaveLength(0);});
test('local/model.embedding.picker-dismiss',async({page})=>{const{api}=await setup(page);await picker(page).click();await search(page).fill('large');await page.keyboard.press('Escape');await expect(picker(page)).toContainText(small);await expect(save(page)).toHaveCount(0);await picker(page).click();await picker(page).click();await expect(page.getByRole('listbox')).toHaveCount(0);await expect(picker(page)).toContainText(small);await picker(page).click();await search(page).fill('large');await page.keyboard.press('ArrowDown');await page.keyboard.press('Enter');await expect(picker(page)).toContainText(large);await expect(save(page)).toBeEnabled();expect(writes(api)).toHaveLength(0);});
test('local/model.embedding.picker-focus',{ tag: '@viewport-matrix' }, async({page},testInfo)=>{await setup(page);for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:width===390?844:1000});await expect(page.getByRole('dialog',{name:'Search embedding models',exact:true})).toHaveCount(0);await picker(page).focus();await page.keyboard.press('Enter');await expect(search(page)).toBeFocused();await page.screenshot({path:testInfo.outputPath(`ma08-${width}.png`),fullPage:true});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.keyboard.press('Escape');await expect(picker(page)).toBeFocused();await page.keyboard.press('Enter');await search(page).fill('large');await page.keyboard.press('ArrowDown');await page.keyboard.press('Enter');await expect(picker(page)).toBeFocused();await picker(page).click();await page.getByRole('heading',{name:'Model Access',exact:true,level:2}).click();await keyMode(page).click();await expect(keyMode(page)).toBeFocused();await expect(page.getByRole('option',{name:'Bring your own keys',exact:true})).toBeVisible();await page.keyboard.press('Escape');await expect(page.getByRole('listbox')).toHaveCount(0);}});
