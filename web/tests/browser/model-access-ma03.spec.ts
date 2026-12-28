import { viewportWidths } from './viewport-lanes';
import {expect,test,type Page} from '@playwright/test';
import {providerDrawer, installModelAccess,providers,openModels} from './model-access-fixture';
import { clickSettledClose } from './drawer-actions';
const panel=providerDrawer;
type Api=Awaited<ReturnType<typeof installModelAccess>>;
const password=(p:Page)=>panel(p).getByLabel('API key',{exact:true});
const requiredPassword=(p:Page)=>panel(p).getByLabel('API key (required)',{exact:true});
const model=(p:Page)=>panel(p).getByRole('switch',{name:'Alpha chat enabled',exact:true});
async function setup(p:Page,prepare?:(api:Api)=>void){const api=await installModelAccess(p);api.config.mode='byo';prepare?.(api);await openModels(p);await expect(providers(p)).toBeVisible();return api;}
async function open(p:Page,name='OpenAI'){const button=providers(p).getByRole('button',{name:`Open ${name}`,exact:true});await expect(button).toBeVisible();await button.click();await expect(p.getByRole('dialog',{name:`${name} Provider`,exact:true})).toBeVisible();await expect(panel(p).getByRole('heading',{name:`${name} Provider`,exact:true})).toBeVisible();}
function bedrock(api:Api){api.config.configurations.push({uuid:'fixture-bedrock-a',provider:'bedrock',provider_type:'llm',has_custom_key:true,allowed_models:['bedrock/claude-a'],key_last_four:'FAKE',auth_mode:'api_key',aws_region:'us-east-1',is_active:true});}
async function auth(p:Page,name:string){await panel(p).getByRole('combobox',{name:'Auth mode',exact:true}).click();await p.getByRole('option',{name,exact:true}).click();}
test('local/model.provider.open',async({page})=>{await setup(page);const button=providers(page).getByRole('button',{name:'Open OpenAI',exact:true});await expect(button).toBeVisible();await button.press('Enter');await expect(panel(page).getByRole('heading',{name:'OpenAI Provider',exact:true})).toBeFocused();await expect(providers(page,true).getByRole('row',{name:/OpenAI/,includeHidden:true})).toHaveAttribute('aria-selected','true');await clickSettledClose(panel(page).getByRole('button',{name:'Close provider details',exact:true}));await providers(page).getByRole('row',{name:/OpenAI/}).getByRole('cell').first().click();await expect(panel(page).getByRole('heading',{name:'OpenAI Provider',exact:true})).toBeVisible();});
test('local/model.provider.hydrate',async({page})=>{await setup(page);await open(page);await expect(password(page)).toHaveValue('');await expect(panel(page).getByText('Key ending in FAKE',{exact:true})).toBeVisible();await expect(model(page)).toBeChecked();await expect(panel(page).getByRole('switch',{name:'Text Embedding 3 Small enabled',exact:true})).toBeChecked();});
test('local/model.provider.api-key.draft',async({page})=>{const api=await setup(page);await open(page);await password(page).fill('fixture-only-replacement');await expect(password(page)).toHaveAttribute('type','password');expect(api.inspect().configurations[0].key_last_four).toBe('FAKE');expect(api.calls.every(c=>c.method==='GET')).toBe(true);api.config.configurations=[];await page.reload();await expect(providers(page)).toBeVisible();await open(page);await expect(requiredPassword(page)).toHaveValue('');await requiredPassword(page).fill('fixture-only-new-key');expect(api.inspect().configurations).toHaveLength(0);expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/model.provider.bedrock.auth-mode',async({page})=>{
 const api=await setup(page,bedrock);await open(page,'Amazon Bedrock');
 await auth(page,'AWS credentials');
 const drawer=panel(page);
 const mode=drawer.getByRole('combobox',{name:'Auth mode',exact:true});
 const option=page.getByRole('option',{name:'AWS credentials',exact:true});
 await expect(drawer.getByLabel('Access key ID (required)',{exact:true})).toBeVisible();
 await expect(drawer.getByLabel('Secret access key (required)',{exact:true})).toBeVisible();
 await expect(password(page)).toHaveCount(0);
 await mode.press('ArrowDown');await expect(option).toBeVisible();
 await page.keyboard.press('Escape');await expect(option).toHaveCount(0);
 await expect(mode).toBeFocused();
 await mode.click();await expect(option).toBeVisible();
 await drawer.getByRole('heading',{name:'Amazon Bedrock Provider',exact:true}).click();
 await expect(option).toHaveCount(0);
 await expect(drawer.getByLabel('Access key ID (required)',{exact:true})).toBeVisible();
 expect(api.inspect().configurations.find(c=>c.provider==='bedrock')!.auth_mode).toBe('api_key');
});
test('local/model.provider.bedrock.region',async({page})=>{const api=await setup(page,bedrock);await open(page,'Amazon Bedrock');await panel(page).getByLabel('AWS region (required)',{exact:true}).fill('us-west-2');await expect(panel(page).getByText('Enter replacement credentials for the new region or auth mode.',{exact:true})).toBeVisible();expect(api.inspect().configurations.find(c=>c.provider==='bedrock')!.aws_region).toBe('us-east-1');});
test('local/model.provider.bedrock.aws-draft',async({page})=>{const api=await setup(page);await open(page,'Amazon Bedrock');await auth(page,'AWS credentials');for(const [name,value]of[['Access key ID (required)','fixture-only-access'],['Secret access key (required)','fixture-only-secret'],['Session token','fixture-only-session']]){const field=panel(page).getByLabel(name,{exact:true});await field.fill(value);await expect(field).toHaveAttribute('type','password');}expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/model.provider.models.search',async({page})=>{await setup(page);await open(page);const search=panel(page).getByRole('searchbox',{name:'Search models',exact:true});await search.fill('  ALPHA ');await expect(model(page)).toBeChecked();await expect(panel(page).getByRole('switch',{name:'Text Embedding 3 Small enabled',exact:true})).toHaveCount(0);await search.fill(' CHAT-A ');await expect(model(page)).toBeChecked();await search.fill('openai/chat-a');await expect(model(page)).toBeChecked();await search.fill('no matching model');await expect(panel(page).getByText('No models match that search.',{exact:true})).toBeVisible();await search.fill('');await expect(panel(page).getByRole('switch',{name:'Text Embedding 3 Small enabled',exact:true})).toBeChecked();});
test('local/model.provider.models.review', async ({ page }) => {
  const longName = 'Vision model ' + 'LongModelIdentity'.repeat(12);
  const api = await setup(page, fixture => {
    const option = fixture.catalog.agentflow_catalog_models.find(model => model.id === 'openai/chat-vision')!;
    option.supports_vision = true;
    option.name = longName;
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await expect(providers(page)).not.toBeVisible();
  await expect(panel(page).getByText(longName, { exact: true })).toBeVisible();
  await expect(panel(page).getByText('vision', { exact: true })).toHaveCount(1);
  await expect(panel(page).getByText('Duplicate lower priority', { exact: true })).toHaveCount(0);
  const reveal = panel(page).getByRole('button', { name: /^Show all columns for / });
  await expect(reveal).toBeVisible();
  await expect(panel(page).getByText('chat-a', { exact: true })).toBeHidden();
  await reveal.press('Enter');
  await expect(panel(page).getByText('chat-a', { exact: true })).toBeVisible();
  await expect(panel(page).getByText('chat-vision', { exact: true })).toHaveAttribute('title', 'openai/chat-vision');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});
test('local/model.provider.allowed-models.draft',async({page})=>{const api=await setup(page),saved=api.inspect();await open(page);await model(page).uncheck();await expect(model(page)).not.toBeChecked();expect(api.inspect()).toEqual(saved);expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/model.provider.models.empty',async({page})=>{const api=await setup(page);await open(page,'Google Gemini');await expect(panel(page).getByText('No supported models are available from this provider.',{exact:true})).toBeVisible();await expect(panel(page).getByText('Loading model options...',{exact:true})).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Save',exact:true}).and(page.locator(':enabled'))).toHaveCount(0);api.catalog.agentflow_catalog_models=[];api.catalog.byo_credential_models=[];await page.reload();await expect(providers(page)).toBeVisible();await open(page);await expect(panel(page).getByText('No supported models are available from this provider.',{exact:true})).toBeVisible();});
test('local/model.provider.close',async({page})=>{const api=await setup(page);await open(page);await clickSettledClose(panel(page).getByRole('button',{name:'Close provider details',exact:true}));await expect(panel(page)).toHaveCount(0);await expect(providers(page)).toBeVisible();expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/model.provider.draft-discard',async({page})=>{
 const api=await setup(page);await open(page);
 const close=panel(page).getByRole('button',{name:'Close provider details',exact:true});
 const dialog=page.getByRole('alertdialog',{name:'Unsaved provider changes',exact:true});
 await password(page).fill('fixture-only-secret');await clickSettledClose(close);
 await dialog.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(password(page)).toHaveValue('fixture-only-secret');await expect(close).toBeFocused();
 await page.keyboard.press('Escape');
 await dialog.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 await expect(providers(page).getByRole('button',{name:'Open OpenAI',exact:true})).toBeFocused();
 await open(page,'Anthropic');await expect(requiredPassword(page)).toHaveValue('');
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/model.provider.focus-return',{tag:'@viewport-matrix'},async({page})=>{
 await setup(page);
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:width===390?844:1000});
  const background=providers(page,true);
  const trigger=providers(page).getByRole('button',{name:'Open OpenAI',exact:true});
  await trigger.click({trial:true});
  const initial=await background.boundingBox();
  await trigger.press('Enter');
  const drawer=page.getByRole('dialog',{name:'OpenAI Provider',exact:true});
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole('heading',{name:'OpenAI Provider',exact:true})).toBeFocused();
  await expect(drawer.getByRole('button',{name:'Close provider details',exact:true})).toBeInViewport();
  await expect(providers(page)).toHaveCount(0);
  expect((await background.boundingBox())?.width).toBe(initial?.width);
  expect((await background.boundingBox())?.x).toBe(initial?.x);
  await expect.poll(async()=>{const bounds=await drawer.boundingBox();return Math.round(bounds!.x+bounds!.width);}).toBe(width);
  expect(Math.round((await drawer.boundingBox())!.width)===width).toBe(width===390);
  if(process.env.MODEL_ACCESS_SHOTS)await page.screenshot({path:test.info().outputPath(`ma03-${width}.png`)});
  await page.keyboard.press('Escape');
  await expect(drawer).toHaveCount(0);await expect(trigger).toBeFocused();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 }
});
