import { viewportWidths } from './viewport-lanes';
import {expect,test,type Page} from '@playwright/test';
import {installModelAccess,providers,openModels,keyMode,chooseKeyMode} from './model-access-fixture';
import {modelAccessDeferred} from '../fixtures/model-access-api';
async function setup(page:Page){const api=Object.assign(await installModelAccess(page),{sourceFailure:false,beforeSource:async()=>{}});await page.route('**/demo/model-access.json?operation=source',async route=>{const body=route.request().postDataJSON();api.calls.push({view:'source',method:route.request().method(),body});await api.beforeSource();if(api.sourceFailure)await route.fulfill({status:422,body:'Source write rejected before apply'});else{api.config.mode=body.mode;await route.fulfill({json:{config:api.inspect()}});}});return api;}
const save=(page:Page)=>page.getByRole('button',{name:'Save settings',exact:true});
const writes=(api:Awaited<ReturnType<typeof setup>>)=>api.calls.filter(c=>c.view==='source');
async function draft(page:Page){await openModels(page);await expect(providers(page)).toBeVisible();await chooseKeyMode(page,'Bring your own keys');}
test('local/model.credential-source.draft',{ tag: '@viewport-matrix' }, async({page},testInfo)=>{
 const api=await setup(page);
 await draft(page);
 await expect(keyMode(page)).toHaveText('Bring your own keys');
 await expect(save(page)).toBeVisible();
 await expect(providers(page).getByRole('columnheader')).toHaveText(['Name','Key','Models']);
 expect(api.inspect().mode).toBe('platform');
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:width===390?844:1000});
  await chooseKeyMode(page,'Platform keys');
  await keyMode(page).press('Enter');
  await expect(page.getByRole('option')).toHaveText(['Platform keys','Bring your own keys']);
  await keyMode(page).press('ArrowDown');
  await keyMode(page).press('Enter');
  await expect(keyMode(page)).toHaveText('Bring your own keys');
  await keyMode(page).press('Enter');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('listbox')).toHaveCount(0);
  await expect(keyMode(page)).toBeFocused();
  await expect(keyMode(page)).toHaveText('Bring your own keys');
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  if(process.env.MODEL_ACCESS_SHOTS)await page.screenshot({path:testInfo.outputPath(`ma02-${width}.png`)});
 }
 expect(writes(api)).toHaveLength(0);
});
test('local/model.credential-source.revert',async({page})=>{const api=await setup(page);await draft(page);await chooseKeyMode(page,'Platform keys');await expect(save(page)).toHaveCount(0);expect(api.inspect().mode).toBe('platform');expect(writes(api)).toHaveLength(0);});
test('local/model.credential-source.readiness-keys',async({page})=>{const api=await setup(page);api.config.configurations=[{uuid:'fixture-external-key',provider:'search',provider_type:'external',has_custom_key:true,allowed_models:['openai/chat-a','openai/text-embedding-3-small'],key_last_four:'FAKE',auth_mode:'api_key',aws_region:null,is_active:true}];await draft(page);await save(page).click();await expect(page.getByText(/Add at least one provider key/).first()).toBeVisible();expect(writes(api)).toHaveLength(0);});
test('local/model.credential-source.readiness-chat',async({page})=>{const api=await setup(page);api.config.configurations[0].allowed_models=['openai/text-embedding-3-small'];api.config.allowed_models=['openai/text-embedding-3-small'];await draft(page);await save(page).click();await expect(page.getByText(/Allow at least one chat model/).first()).toBeVisible();expect(writes(api)).toHaveLength(0);});
test('local/model.credential-source.readiness-embedding',async({page})=>{const api=await setup(page);api.config.configurations[0].allowed_models=['openai/chat-a'];api.config.allowed_models=['openai/chat-a'];await draft(page);await save(page).click();await expect(page.getByText(/Allow one OpenAI embedding model/).first()).toBeVisible();expect(writes(api)).toHaveLength(0);});
test('local/model.credential-source.select',async({page})=>{const api=await setup(page),before=api.inspect().configurations,pending=modelAccessDeferred();api.beforeSource=()=>pending.promise;await draft(page);await save(page).click();await expect(save(page)).toBeDisabled();await expect(keyMode(page)).toBeDisabled();expect(writes(api)).toHaveLength(1);pending.resolve();await expect(page.getByRole('status').filter({hasText:'Tenant keys saved as the active source.'})).toBeVisible();await expect(save(page)).toHaveCount(0);expect(api.inspect().mode).toBe('byo');expect(api.inspect().configurations).toEqual(before);await chooseKeyMode(page,'Platform keys');await save(page).click();await expect(page.getByRole('status').filter({hasText:'Platform keys saved as the active source.'})).toBeVisible();expect(api.inspect().mode).toBe('platform');});
test('local/model.credential-source.failure',async({page})=>{const api=await setup(page);api.sourceFailure=true;await draft(page);await save(page).click();await expect(page.getByRole('alert')).toContainText('Couldn’t save source.');await expect(keyMode(page)).toHaveText('Bring your own keys');expect(api.inspect().mode).toBe('platform');api.sourceFailure=false;await save(page).click();await expect(page.getByRole('status').filter({hasText:'Tenant keys saved as the active source.'})).toBeVisible();expect(api.inspect().mode).toBe('byo');});
test('local/model.credential-source.readiness-authority',async({page})=>{const api=await setup(page);api.config.configurations[0].allowed_models=['openai/not-in-catalog','openai/text-embedding-3-small'];api.config.allowed_models=['openai/not-in-catalog','openai/text-embedding-3-small'];await draft(page);await save(page).click();await expect(page.getByText(/Allow at least one chat model/).first()).toBeVisible();expect(writes(api)).toHaveLength(0);});
