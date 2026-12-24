import {modelAccessDeferred} from '../fixtures/model-access-api';
import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import {providerDrawer,  keyMode, chooseKeyMode} from './model-access-fixture';
import {productId} from '../fixtures/sdk-agents-api';
import {modelAccessSdkWire} from '../fixtures/sdk-model-access-api';
import { clickSettledClose } from './drawer-actions';

type Wire=ReturnType<typeof modelAccessSdkWire>;
const providers=(page:Page)=>page.getByRole('table',{name:'Model providers',exact:true});
const panel=providerDrawer;
const navigation=(page:Page,label:string)=>page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:label,exact:true});
const writes=(wire:Wire)=>wire.calls.filter(call=>call.method!=='GET'&&call.path.startsWith('/api/v1/llm/config')&&!call.path.endsWith('/test-key')&&!call.path.endsWith('/discover'));

test('SDK provider readback shows an authoritative source change immediately',async({page,context})=>{
 const {wire}=await setup(context,page);
 wire.setBefore(async call=>{if(call.method==='POST'&&call.path==='/api/v1/llm/config')wire.state().config.mode='byo';});
 await chooseKeyMode(page,'Bring your own keys');await openProvider(page);
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-source-readback');
 await panel(page).getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();
 expect(wire.state().inspect().mode).toBe('byo');
 await expect(keyMode(page,true)).toHaveText('Bring your own keys');
 expect(writes(wire).map(call=>[call.method,call.path])).toEqual([['POST','/api/v1/llm/config']]);
});

test('SDK BYO setup keeps tenant embedding selection out of provider allowlists',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>{wire.state().config.configurations[0]!.allowed_models=['openai/chat-a'];wire.state().config.allowed_models=['openai/chat-a'];});
 await chooseKeyMode(page,'Bring your own keys');await openProvider(page);
 await expect(panel(page).getByRole('switch',{name:'Text Embedding 3 Small enabled',exact:true})).toHaveCount(0);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close provider details',exact:true}));
 await page.getByRole('button',{name:'Save settings',exact:true}).click();
 await expect(page.getByRole('status').filter({hasText:'Tenant keys saved as the active source.'})).toBeVisible();
 expect(wire.state().inspect().mode).toBe('byo');
 await expect(keyMode(page)).toHaveText('Bring your own keys');
});

test('the page save confirms a required embedding change before enabling tenant keys',async({page,context})=>{
 const {wire}=await setup(context,page,fixture=>{
  fixture.state().config.enabled_embedding_models=['unkeyed/embedding-model'];
 });
 await chooseKeyMode(page,'Bring your own keys');
 await expect(page.getByText(/Choose an embedding model backed by a saved provider key/)).toBeVisible();
 await page.getByRole('button',{name:'Choose embedding model',exact:true}).click();
 await page.getByRole('option',{name:'Text Embedding 3 Large',exact:true}).click();
 await page.getByRole('button',{name:'Save settings',exact:true}).click();
 await expect(page.getByRole('region',{name:'Model Access changes',exact:true})).toHaveCount(0);
 expect(writes(wire).map(call=>call.path)).toEqual(['/api/v1/llm/config/embedding-availability','/api/v1/llm/config/mode']);
 expect(wire.state().inspect().mode).toBe('byo');
 expect(wire.state().inspect().enabled_embedding_models).toEqual(['openai/text-embedding-3-large']);
});
async function setup(context:BrowserContext,page:Page,prepare=(wire:Wire)=>{},ready=true){
 const wire=modelAccessSdkWire(),demoReads:string[]=[];prepare(wire);
 page.on('request',request=>{if(new URL(request.url()).pathname.startsWith('/demo/'))demoReads.push(new URL(request.url()).pathname);});
 const {api}=await connect(context,page,undefined,api=>{
  const core=api.fetcher;api.fetcher=async(input,init)=>{
   const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url);
   return url.pathname.endsWith('/api/v1/settings')||url.pathname.includes('/api/v1/llm/config')?wire.fetcher(input,init):core(input,init);
  };
 });
 await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();
 await navigation(page,'Model Access').click();await expect(page.getByRole('heading',{name:'Model Access',exact:true, level: 1})).toBeVisible();
 if(ready){await expect(providers(page)).toBeVisible();}
 expect(demoReads).toEqual([]);return{wire,api,demoReads};
}
async function openProvider(page:Page,name='OpenAI'){await providers(page).getByRole('button',{name:`Open ${name}`,exact:true}).click();await expect(panel(page).getByRole('heading',{name:`${name} Provider`,exact:true})).toBeVisible();}

test('SDK Model Access loads authoritative tenant data without demo or selected-scope headers',async({page,context})=>{
 const {wire,demoReads}=await setup(context,page);
 await expect(page.getByRole('heading',{name:'Model Access',exact:true, level: 1})).toBeVisible();
 await expect(providers(page).getByRole('button',{name:'Open OpenAI',exact:true})).toBeVisible();
 await openProvider(page);await expect(panel(page)).toContainText('Alpha chat');
 expect(wire.calls.some(call=>call.path==='/api/v1/settings')).toBe(true);
 expect(wire.calls.some(call=>call.path.endsWith('/model-options'))).toBe(true);
 expect(wire.calls.every(call=>call.authenticated&&Object.keys(call.scopeHeaders).length===0)).toBe(true);
 expect(demoReads).toEqual([]);expect(writes(wire)).toHaveLength(0);
});

test('SDK source PUT followed by denied internal read remains unconfirmed and checks without another PUT',async({page,context})=>{
 const {wire}=await setup(context,page);wire.outcomes.set('source','readback-failed');wire.setSourceReadbackStatus(403);
 await chooseKeyMode(page,'Bring your own keys');await page.getByRole('button',{name:'Save settings',exact:true}).click();
 await expect(page.getByRole('alert')).toContainText('permission');
 await expect(page.getByText('Source change outcome unconfirmed.',{exact:true})).toBeVisible();
 await expect(page.locator('input[type="password"]')).toHaveCount(0);
 expect(wire.state().config.mode).toBe('byo');expect(writes(wire)).toHaveLength(1);
 await navigation(page,'Tools').click();await expect(page).toHaveURL(/configuration\/model-access/);
 wire.failures.clear();await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
 await expect(page.getByText('You don’t have permission to read model access.',{exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:'Check saved operation',exact:true}).click();
 await expect(page.getByText('Saved state loaded. Review it before making another change.',{exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Review saved operation',exact:true}).click();await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
 await expect(keyMode(page)).toHaveText('Bring your own keys');expect(writes(wire)).toHaveLength(1);
});

test('SDK provider replacement confirms metadata and reload while retaining the active source',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo'),before=wire.state().inspect(),key='fixture-only-sdk-new-KEY9';
 await openProvider(page);await panel(page).getByLabel('API key',{exact:true}).fill(key);await panel(page).getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('');
 expect(wire.hasReplacement('sdk-tenant-a','openai',key)).toBe(true);expect(wire.state().config.mode).toBe(before.mode);
 expect(writes(wire).map(call=>[call.method,call.path])).toEqual([['POST','/api/v1/llm/config']]);
 expect(JSON.stringify(wire.calls)).not.toContain(key);await page.reload();await expect(providers(page)).toBeVisible();await openProvider(page);
 await expect(panel(page)).toContainText('Key ending in KEY9');await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('');
});

test('SDK availability and embedding writes keep the other saved domains independent',async({page,context})=>{
 const {wire}=await setup(context,page),before=wire.state().inspect();await openProvider(page);
 await panel(page).getByRole('switch',{name:'Alpha chat enabled',exact:true}).uncheck();await expect(panel(page).getByText('Availability saved.',{exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close provider details',exact:true}));
 await page.getByRole('button',{name:'Choose embedding model',exact:true}).click();await page.getByRole('option',{name:'Text Embedding 3 Large',exact:true}).click();
 await page.getByRole('button',{name:'Save settings',exact:true}).click();await expect(page.getByText('Embedding model saved.',{exact:true})).toBeVisible();
 const saved=wire.state().inspect();expect(saved.mode).toBe(before.mode);expect(saved.configurations).toEqual(before.configurations);expect(saved.helper_models).toEqual(before.helper_models);expect(saved.resolved_reflection_model).toBe(before.resolved_reflection_model);
 expect(saved.enabled_embedding_models).toEqual(['openai/text-embedding-3-large']);expect(saved.enabled_models).not.toContain('openai/chat-a');
 expect(writes(wire).map(call=>[call.method,call.path])).toEqual([['PUT','/api/v1/llm/config/availability'],['PUT','/api/v1/llm/config/embedding-availability']]);
});

test('SDK denied admin read clears an open credential draft and never fabricates an empty configuration',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo');await openProvider(page);
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-denied-secret');wire.identity.admin=false;
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
 await expect(panel(page)).toHaveCount(0);await expect(page.locator('input[type="password"]')).toHaveCount(0);await expect(providers(page)).toHaveCount(0);
 await expect(page.getByRole('alert')).toContainText(/permission|admin/i);expect(writes(wire)).toHaveLength(0);
});

test('SDK tenant identity refresh clears old drafts and independently loads the new tenant',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo'),before=wire.state().inspect();await openProvider(page);
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-old-tenant-draft');
 wire.identity.tenant='sdk-tenant-b';wire.identity.user='sdk-user-b';const next=wire.state();next.config.mode='byo';next.config.configurations[0].key_last_four='BETA';next.config.provider_options.find(value=>value.provider==='openai')!.display_name='New tenant provider';
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(panel(page)).toHaveCount(0);await openProvider(page,'New tenant provider');
 await expect(panel(page)).toContainText('BETA');await expect(panel(page)).not.toContainText('FAKE');await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('');
 expect(wire.state('sdk-tenant-a').inspect()).toEqual(before);expect(writes(wire)).toHaveLength(0);
});

test('SDK malformed successful configuration fails visibly instead of becoming SDK default settings',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.malformed.add('GET /api/v1/llm/config'),false);
 await expect(page.getByRole('alert')).toContainText(/couldn’t|unavailable|invalid/i);await expect(providers(page)).toHaveCount(0);expect(writes(wire)).toHaveLength(0);
 wire.malformed.clear();await page.getByRole('button',{name:'Retry model access',exact:true}).click();await expect(providers(page)).toBeVisible();
});

test('SDK new provider save and delete use the real wire contracts without activating a source',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo'),before=wire.state().inspect();await openProvider(page,'Anthropic');
 await panel(page).getByLabel('API key (required)',{exact:true}).fill('fixture-only-anthropic-key');await panel(page).getByRole('switch',{name:'Beta chat enabled',exact:true}).check();
 await panel(page).getByRole('button',{name:'Save',exact:true}).click();await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();
 const created=wire.state().config.configurations.find(value=>value.provider==='anthropic');expect(created).toBeTruthy();
 await panel(page).getByRole('button',{name:'Remove Provider',exact:true}).click();await page.getByRole('alertdialog',{name:'Remove Anthropic provider?',exact:true}).getByRole('button',{name:'Remove provider',exact:true}).click();
 await expect(page.getByText('Provider removed.',{exact:true})).toBeVisible();expect(wire.state().config.configurations.some(value=>value.provider==='anthropic')).toBe(false);expect(wire.state().config.mode).toBe(before.mode);
 expect(writes(wire).map(call=>[call.method,call.path])).toEqual([['POST','/api/v1/llm/config'],['DELETE',`/api/v1/llm/config/${created!.uuid}`]]);
});

test('SDK key test and Bedrock discovery do not persist credentials or change source',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo'),before=wire.state().inspect();await openProvider(page);
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-test-key');await panel(page).getByRole('button',{name:'Test Key',exact:true}).click();await expect(panel(page).getByText('API key test succeeded.',{exact:true})).toBeVisible();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close provider details',exact:true}));await page.getByRole('alertdialog',{name:'Unsaved provider changes',exact:true}).getByRole('button',{name:'Discard changes',exact:true}).click();
 await openProvider(page,'Amazon Bedrock');await panel(page).getByLabel('AWS region (required)',{exact:true}).fill('us-east-1');await panel(page).getByLabel('API key (required)',{exact:true}).fill('fixture-only-bedrock-test');
 await panel(page).getByRole('button',{name:'Discover models',exact:true}).click();await expect(panel(page).getByText('Bedrock models discovered.',{exact:true})).toBeVisible();
 expect(wire.calls.some(call=>call.method==='POST'&&call.path.endsWith('/test-key'))).toBe(true);expect(wire.calls.some(call=>call.method==='POST'&&call.path.endsWith('/model-options/discover'))).toBe(true);
 expect(wire.state().inspect()).toEqual(before);expect(writes(wire)).toHaveLength(0);
});

test('SDK Model Access deep link preserves product context and fragment through sign-in',async({page,context})=>{
 const wire=modelAccessSdkWire(),query=`provider=standalone&scopeType=product&scopeId=${productId}#embedding`;
 const {auth}=await connect(context,page,query,api=>{const core=api.fetcher;api.fetcher=(input,init)=>String(input).includes('/api/v1/settings')||String(input).includes('/api/v1/llm/config')?wire.fetcher(input,init):core(input,init);},'/configuration/model-access');
 await expect(page.getByRole('button',{name:'Sign in',exact:true})).toHaveCount(0);expect(auth.tokenRequests()).toBeGreaterThan(0);
 await expect(page).toHaveURL(new RegExp(`/configuration/model-access\\?provider=standalone&scopeType=product&scopeId=${productId}#embedding$`));
 await expect(providers(page)).toBeVisible();expect(wire.calls.every(call=>Object.keys(call.scopeHeaders).length===0)).toBe(true);
});

test('SDK confirmed provider save refreshes the current eligibility catalog without replacing other saved domains',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo'),before=wire.state().inspect();await openProvider(page);
 wire.setBefore(async call=>{if(call.method==='POST'&&call.path==='/api/v1/llm/config'){
  const model=wire.state().catalog.agentflow_catalog_models.find(value=>value.id==='openai/chat-a')!;model.name='Newly unavailable chat';model.available=false;model.availability_reason='Synthetic eligibility changed after credential save';
 }});
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-eligibility-replacement');await panel(page).getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();
 await expect(panel(page).getByText('Newly unavailable chat',{exact:true})).toBeVisible();
 expect(wire.state().config.mode).toBe(before.mode);expect(wire.state().config.enabled_models).toEqual(before.enabled_models);expect(wire.state().config.enabled_embedding_models).toEqual(before.enabled_embedding_models);expect(wire.state().config.helper_models).toEqual(before.helper_models);
});

test('SDK catalog refresh failure retains a confirmed provider save and retries only the read',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo');await openProvider(page);
 wire.state().catalog.agentflow_catalog_models[0].name='Recovered catalog choice';wire.failures.set('GET /api/v1/llm/config/model-options',503);
 await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-catalog-retry');await panel(page).getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();await expect(page.getByRole('alert')).toContainText('Saved provider settings are confirmed.');
 await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('');await expect(panel(page).getByLabel('API key',{exact:true})).toBeDisabled();expect(writes(wire)).toHaveLength(1);
 wire.failures.clear();await page.getByRole('button',{name:'Retry model choices',exact:true}).click();await expect(panel(page).getByText('Recovered catalog choice',{exact:true})).toBeVisible();
 await expect(panel(page).getByLabel('API key',{exact:true})).toBeEnabled();await expect(panel(page).getByText('Provider saved.',{exact:true})).toBeVisible();expect(writes(wire)).toHaveLength(1);
});

test('SDK provider Clear restores the allowed models and removes replacement credentials',async({page,context})=>{
 const {wire}=await setup(context,page,wire=>wire.state().config.mode='byo');
 await openProvider(page);
 const save=panel(page).getByRole('button',{name:'Save',exact:true});
 const key=panel(page).getByLabel('API key',{exact:true});
 const model=panel(page).getByRole('switch',{name:'Alpha chat enabled',exact:true});
 const vision=panel(page).getByRole('switch',{name:'Vision chat enabled',exact:true});
 await expect(save).toHaveCount(0);
 await expect(model).toBeChecked();
 await key.fill('fixture-only-discard-credential');
 await model.uncheck();
 await expect(save).toBeInViewport();
 const reading=modelAccessDeferred(),finish=modelAccessDeferred();
 wire.setBefore(async call=>{
  if(call.method==='GET'&&call.path==='/api/v1/llm/config'){
   reading.resolve();
   await finish.promise;
  }
 });
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
 await reading.promise;
 await panel(page).getByRole('button',{name:'Clear',exact:true}).click();
 await expect(key).toHaveValue('');
 await expect(model).toBeChecked();
 await expect(save).toHaveCount(0);
 wire.state().config.configurations[0]!.allowed_models.push('openai/chat-vision');
 finish.resolve();
 await expect(vision).toBeChecked();
 await expect(save).toHaveCount(0);
 expect(writes(wire)).toHaveLength(0);
});

test('admin sees Automatic resolution and saves a PDF default independently',async({page,context})=>{
 let model='auto';
 await page.route('**/api/v1/llm/config/pdf-vision',async route=>{
  if(route.request().method()==='PUT'){
   model=route.request().postDataJSON().model;
   await route.fulfill({json:{model}});
  }else await route.fulfill({json:{model,automatic:'openai/chat-a',choices:[{id:'openai/chat-a',name:'Alpha chat',provider:'openai'}]}});
 });
 await setup(context,page);
 const picker=page.getByRole('combobox',{name:'PDF vision model',exact:true});
 await expect(picker).toContainText('Automatic — Alpha chat (OpenAI)');
 await picker.click();
 await page.getByRole('option',{name:'Alpha chat (OpenAI)',exact:true}).click();
 await expect(page.getByText('PDF vision model saved.',{exact:true})).toBeVisible();
 expect(model).toBe('openai/chat-a');
});
