import { viewportWidths } from './viewport-lanes';
import { modelAccessApi, modelOption } from '../fixtures/model-access-api';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { connect } from './sdk-workspace-fixture';
import type { sdkApiFixture } from '../fixtures/sdk-agents-api';
import { productId } from '../fixtures/sdk-agents-api';
import { deferred } from '../fixtures/knowledge-bases-api';
import { openSettingsSection } from './settings-sections';
import { clickSettledClose } from './drawer-actions';
type Api = ReturnType<typeof sdkApiFixture>;
const endpoint = '/api/v1/knowledge-bases';
const panel = (p:Page) => p.getByRole('dialog',{name:'Create Knowledge Base',exact:true});
const detail = (p:Page) => p.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
const activity = (p:Page) => p.getByRole('region',{name:'Knowledge base creation activity',exact:true});
const posts = (api:Api) => api.calls.filter(c=>c.method==='POST'&&c.path.startsWith(endpoint));
const submit = (p:Page) => panel(p).getByRole('button',{name:'Create knowledge base',exact:true}).click();
async function start(context:Parameters<typeof connect>[0],page:Page,prepare?:(api:Api)=>void){const {api}=await connect(context,page,undefined,prepare);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Knowledge Bases',exact:true}).click();await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();return api;}
async function draft(p:Page,name='Created guide'){await panel(p).getByLabel('Source files',{exact:true}).setInputFiles([{name:'guide.txt',mimeType:'text/plain',buffer:Buffer.from('Actual retained source bytes')},{name:'guide.txt',mimeType:'text/plain',buffer:Buffer.from('Second occurrence')}]);await panel(p).getByRole('textbox',{name:'Name (required)',exact:true}).fill(name);}
async function close(p:Page){await clickSettledClose(panel(p).getByRole('button',{name:'Close knowledge base creation',exact:true}));}

test('local/knowledge-base.create.invalid-submit',async({context,page})=>{const api=await start(context,page);await panel(page).getByLabel('Source files',{exact:true}).setInputFiles({name:'guide.txt',mimeType:'text/plain',buffer:Buffer.from('Guide')});await panel(page).getByRole('textbox',{name:'Name (required)',exact:true}).fill('   ');await submit(page);await expect(panel(page).getByText('Name is required',{exact:true})).toBeVisible();await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toBeFocused();expect(posts(api)).toHaveLength(0);await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeEnabled();});
test('local/knowledge-base.create.busy', async ({ context, page }) => {
 const api = await start(context, page);
 const capabilitiesStarted = deferred();
 const releaseCapabilities = deferred();
 api.setBeforeRequest(async call => {
  if (call.method !== 'POST' || call.path !== endpoint) return;
  capabilitiesStarted.resolve();
  await releaseCapabilities.promise;
 });
 await draft(page);
 const create = panel(page);
 try {
  await submit(page);
  await capabilitiesStarted.promise;
  await expect(create.getByRole('status').filter({ hasText: 'Submitting creation…' })).toBeVisible();
  await expect(create.locator('fieldset.kb-create-controls')).toHaveAttribute('inert', '');
  const filesSource = create.locator('input[name="kb-source"][value="files"]');
  await expect(filesSource).toBeChecked();
  await expect(filesSource).toBeDisabled();
  await expect(create.locator('input[name="kb-source"][value="website"]')).toBeDisabled();
  await expect(create.getByRole('button', { name: 'Close knowledge base creation', exact: true })).toBeEnabled();
  const createButton = create.getByRole('button', { name: 'Create knowledge base', exact: true });
  await expect(createButton).toBeDisabled();
  await createButton.click({ force: true });
  await page.keyboard.press('Enter');
  expect(posts(api)).toHaveLength(1);
 } finally {
  releaseCapabilities.resolve();
 }
 await expect(detail(page).getByRole('heading', { name: 'Created guide', exact: true })).toBeVisible();
 expect(posts(api)).toHaveLength(1);
});
for(const [mode,expected] of [['off','native-only'],['on','openrouter/google/gemma-3-27b-it'],['retry','native-only'],['back off','native-only'],['override','openai/other'],['unavailable','native-only']] as const){
 test('PDF creation submits vision '+mode,async({context,page})=>{
  const models=modelAccessApi();
  await page.route('**/api/v1/llm/config/pdf-vision',route=>route.fulfill({json:{
   model:mode==='unavailable'?'openai/removed':'openrouter/google/gemma-3-27b-it',automatic:null,choices:[{id:'openrouter/google/gemma-3-27b-it',name:'Google Gemma 3 27B',provider:'openrouter'},{id:'openai/other',name:'Other',provider:'openai'}],
  }}));
  models.catalog.agentflow_catalog_models[1]!.supports_vision=true;
  models.catalog.agentflow_catalog_models[1]!.provider_accessible=false;
  models.config.available_chat_models=['openrouter/google/gemma-3-27b-it'];
  const embedding='openrouter/openai/text-embedding-3-small';
  models.config.enabled_embedding_models=[embedding];
  models.catalog.agentflow_catalog_models.push(modelOption(embedding,'openrouter','embedding','Text Embedding 3 Small'));
  await page.route('**/api/v1/llm/config',route=>route.fulfill({json:models.config}));
  await page.route('**/api/v1/llm/config/model-options',route=>route.fulfill({json:models.catalog}));
  const api=await start(context,page);
  if(mode==='retry')await page.route('**/api/v1/llm/config/pdf-vision',route=>route.fulfill({status:503,json:{}}),{times:1});
  await panel(page).getByLabel('Source files',{exact:true}).setInputFiles({name:'scan.PDF',mimeType:'application/pdf',buffer:Buffer.from('PDF fixture')});
  await panel(page).getByRole('textbox',{name:'Name (required)',exact:true}).fill('PDF guide');
  const toggle=panel(page).getByRole('switch',{name:'Read images in PDFs',exact:true});
  const picker=panel(page).getByRole('combobox',{name:'PDF vision model',exact:true});
  if(mode==='retry'){
   await expect(panel(page).getByText(/Only document text will be indexed/)).toBeVisible();
   await panel(page).getByRole('button',{name:'Retry loading vision models'}).click();
   await expect(panel(page).getByRole('textbox',{name:'Name (required)',exact:true})).toHaveValue('PDF guide');
   await expect(panel(page).getByRole('button',{name:/Remove scan.PDF/i})).toBeVisible();
   await expect(toggle).toBeEnabled();
  }
  await expect(panel(page).getByRole('combobox',{name:'Embedding model',exact:true})).toHaveText('Text Embedding 3 Small (OpenRouter) · Default');
  await expect(toggle).not.toBeChecked();
  await expect(picker).toHaveCount(0);
  if(mode!=='off'&&mode!=='retry'){
   await toggle.click();
   if(mode==='unavailable'){
    await expect(picker).toHaveAttribute('data-placeholder-shown','');
    await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeDisabled();
    await toggle.click();
   }else await expect(picker).toContainText('Google Gemma 3 27B (OpenRouter) · Default');
   if(mode==='back off')await toggle.click();
   if(mode==='override'){
    await picker.click();
    await page.getByRole('option',{name:'Other (OpenAI)',exact:true}).click();
   }
  }
  await submit(page);
  await expect.poll(()=>posts(api)[0]?.body.image_text_model).toBe(expected);
 });
}
test('local/knowledge-base.create.files', async ({ context, page }) => {
 const models = modelAccessApi();
 const id = 'openrouter/openai/text-embedding-3-small';
 models.catalog.agentflow_catalog_models = [modelOption(id,'openrouter','embedding','Text Embedding 3 Small (OpenRouter)')];
 await page.route('**/api/v1/llm/config',route=>route.fulfill({json:models.config}));
 await page.route('**/api/v1/llm/config/model-options',route=>route.fulfill({json:models.catalog}));
 const api = await start(context, page);
 await draft(page);
 await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeEnabled();
 await expect(panel(page).getByRole('combobox',{name:'Embedding model',exact:true})).toHaveText('Text Embedding 3 Small (OpenRouter)');
 await panel(page).getByRole('textbox', { name: 'Description', exact: true }).fill('Saved source description');
 await panel(page).getByRole('textbox', { name: 'Group', exact: true }).fill('Guides');
 await panel(page).getByRole('textbox', { name: 'Tags', exact: true }).fill(' first, second ,, ');
 await submit(page);

 const created = detail(page);
 await expect(created.getByRole('heading', { name: 'Created guide', exact: true })).toBeVisible();
 await expect(created.getByText('Saved source description', { exact: true })).toBeVisible();

 const call = posts(api)[0]!;
 const files = call.body.files as File[];
 expect(files.map(file => file.name)).toEqual(['guide.txt', 'guide.txt']);
 expect(await Promise.all(files.map(file => file.text()))).toEqual(['Actual retained source bytes', 'Second occurrence']);
 expect(call.body).toMatchObject({
  embedding_model: id,
  name: 'Created guide', description: 'Saved source description', group: 'Guides', tags: 'first,second',
  chunk_size: '1200', overlap_percentage: '0.15', vector_db_type: 'pgvector', enable_llm_enrichment: 'false',
 });
 expect(call.body).not.toHaveProperty('image_text_model');
 expect(call.body.visibility).toBe('private');
 expect(api.knowledgeBases[0]!.description).toBe('Saved source description');

 api.knowledgeBases[0]!.description = 'Independent saved reload';
 const closeDetails = created.getByRole('button', { name: 'Close knowledge base details', exact: true });
 await clickSettledClose(closeDetails);
 await expect(activity(page).getByRole('article').filter({ hasText: 'Created guide' })).toContainText('Accepted');
 await page.getByRole('button', { name: 'Open Created guide', exact: true }).click();
 await expect(created.getByText('Independent saved reload', { exact: true })).toBeVisible();
 await closeDetails.click();
 await page.getByRole('button', { name: 'Create Knowledge Base', exact: true }).click();
 await expect(panel(page).getByRole('button', { name: 'Choose files', exact: true })).toBeVisible();
 await expect(panel(page).getByRole('textbox', { name: 'Name (required)', exact: true })).toHaveCount(0);
 await expect(panel(page).getByRole('list', { name: 'Selected files', exact: true })).toHaveCount(0);
});
test('local/knowledge-base.create.website', async ({ context, page }) => {
  const api = await start(context, page);
  const create = panel(page);
  await create.getByRole('radio', { name: 'Website URL', exact: true }).press('Space');
  await create.getByRole('textbox', { name: 'Name (required)', exact: true }).fill('Website guide');
  await create.getByRole('textbox', { name: 'Website URL (required)', exact: true }).fill(' example.com/docs ');
  await create.getByRole('combobox',{name:'Visibility',exact:true}).click();
  await page.getByRole('option',{name:'Public',exact:true}).click();
  await openSettingsSection(create, 'Crawl settings');
  await create.getByRole('textbox', { name: 'Include URL patterns', exact: true }).fill(' docs/*,\n guides/* ');
  await submit(page);
  await expect(create).toBeHidden();

  const saved = detail(page);
  await expect(saved.getByRole('heading', { name: 'Website guide', exact: true })).toBeVisible();
  await expect(saved.getByText('This knowledge base is processing.', { exact: true })).toBeVisible({ timeout: 1500 });
  expect(posts(api)[0]!.path).toBe(endpoint + '/from-url');
  expect(posts(api)[0]!.body).toMatchObject({
    visibility:'public',
    website_url: 'https://example.com/docs',
    max_crawl_depth: '3',
    max_crawl_pages: '20',
    crawl_delay: '1',
    include_patterns: '["docs/*","guides/*"]',
  });
});
test('local/knowledge-base.create.capabilities', async ({ context, page }) => {
  const api = await start(context, page, a => {
    a.creation.operations = true;
    a.creation.result = 'operation';
  });
  await draft(page);
  await submit(page);
  await expect(activity(page)).toContainText('creation-1', { timeout: 1500 });
  expect(posts(api)[0]!.headers.has('idempotency-key')).toBe(false);
  expect(api.knowledgeBaseOperations.size).toBe(1);
  await page.getByRole('button', { name: 'Create Knowledge Base', exact: true }).click();
  await panel(page).getByRole('radio', { name: 'Website URL', exact: true }).press('Space');
  await panel(page).getByRole('textbox', { name: 'Name (required)', exact: true }).fill('Operation website');
  await panel(page).getByRole('textbox', { name: 'Website URL (required)', exact: true }).fill('example.com');
  await submit(page);
  await expect(activity(page)).toContainText('creation-2');
  expect(posts(api)[1]!.path).toBe(endpoint + '/from-url');
  expect(posts(api)[1]!.headers.has('idempotency-key')).toBe(false);

  const details = detail(page);
  for (const mode of [false, undefined]) {
    api.creation.operations = mode;
    api.creation.result = 'ready';
    await page.getByRole('button', { name: 'Create Knowledge Base', exact: true }).click();
    await draft(page, `Legacy ${String(mode)}`);
    await submit(page);
    await expect(details).toBeVisible();
    expect(posts(api).at(-1)!.headers.has('idempotency-key')).toBe(false);
    await clickSettledClose(details.getByRole('button', { name: 'Close knowledge base details', exact: true }));
    await expect(details).toBeHidden();
  }
});
test('local/knowledge-base.create.without-capabilities-endpoint', async ({ context, page }) => {
  const api = await start(context, page);
  await draft(page);
  await submit(page);
  await expect.poll(() => posts(api).length).toBe(1);
  await expect(detail(page)).toBeVisible();
  expect(api.calls.filter(call => call.path === `${endpoint}/capabilities`)).toEqual([]);
  expect(posts(api)).toHaveLength(1);
  expect(posts(api)[0]!.headers.has('idempotency-key')).toBe(false);
});
test('local/knowledge-base.create.error',async({context,page})=>{const api=await start(context,page,a=>a.failures.set(`POST ${endpoint}`,422));await draft(page);await submit(page);await expect(panel(page).getByRole('alert')).toContainText('Synthetic failure',{timeout:1500});await expect(panel(page).locator('input[name="name"]')).toHaveValue('Created guide');await expect(panel(page).getByRole('list',{name:'Selected files',exact:true}).getByRole('listitem')).toHaveCount(2);await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeEnabled();expect(api.knowledgeBases).toEqual([]);});
test('local/knowledge-base.create.retry',async({context,page})=>{const api=await start(context,page,a=>{a.creation.operations=true;a.failures.set(`POST ${endpoint}`,403);});await draft(page);await submit(page);await expect(panel(page).getByRole('alert')).toContainText('Synthetic failure',{timeout:1500});api.failures.clear();await submit(page);await expect(detail(page)).toBeVisible();expect(posts(api)).toHaveLength(2);expect(posts(api).every(call=>!call.headers.has('idempotency-key'))).toBe(true);expect(api.knowledgeBases).toHaveLength(1);});
test('local/knowledge-base.creation.pending-row',async({context,page})=>{const api=await start(context,page,a=>a.creation.result='pending');await draft(page);await submit(page);await expect(page.getByRole('button',{name:'Open Created guide',exact:true})).toBeVisible({timeout:1500});const row=page.getByRole('row').filter({has:page.getByRole('button',{name:'Open Created guide',exact:true})});await expect(row).toContainText('Processing');await expect(row.locator('td').nth(2)).toHaveText('0');expect(posts(api)).toHaveLength(1);expect(api.knowledgeBases).toHaveLength(1);});
test('local/knowledge-base.creation.poll-list',async({context,page})=>{const api=await start(context,page,a=>a.creation.result='pending');await page.clock.install();await draft(page);await submit(page);await expect(page.getByRole('button',{name:'Open Created guide',exact:true})).toBeVisible({timeout:1500});const before=api.calls.filter(c=>c.path===endpoint&&c.method==='GET').length;api.failures.set(`GET ${endpoint}`,503);await page.clock.runFor(3100);await expect.poll(()=>api.calls.filter(c=>c.path===endpoint&&c.method==='GET').length).toBeGreaterThan(before);await expect(page.getByRole('button',{name:'Open Created guide',exact:true})).toBeVisible();await expect(page.getByText('Couldn’t load knowledge bases.',{exact:true})).toHaveCount(0);});
test('local/knowledge-base.creation.deduplicate', async ({ context, page }) => {
  const api = await start(context, page, fixture => { fixture.creation.result = 'pending'; });
  await page.clock.install();
  await draft(page);
  await submit(page);
  const banner = activity(page).getByRole('article').filter({ hasText: 'Created guide' });
  await expect(page.getByRole('button', { name: 'Open Created guide', exact: true })).toBeVisible();
  await expect(banner).toContainText('Indexing may still be in progress.');

  api.hiddenKnowledgeBases.clear();
  const record = api.knowledgeBases[0]!;
  record.name = 'Listed processing guide';
  await page.clock.runFor(3100);
  const listed = page.getByRole('button', { name: 'Open Listed processing guide', exact: true });
  await expect(listed).toHaveCount(1);
  await expect(page.getByRole('button', { name: 'Open Created guide', exact: true })).toHaveCount(0);
  await expect(banner).toContainText('Indexing may still be in progress.');
  api.failures.delete(`GET ${endpoint}/${record.id}`);
  await listed.click();
  const overview = detail(page);
  await expect(overview.getByText('This knowledge base is processing.', { exact: true })).toBeVisible();

  record.processing_status = 'completed';
  record.file_count = 1;
  record.chunk_count = 1;
  await page.clock.runFor(3100);
  const statistics = overview.locator('section').filter({ has: page.getByRole('heading', { name: 'Statistics', exact: true }) });
  await expect(statistics.locator('dd').filter({ hasText: /^1$/ })).toHaveCount(2);
  await expect(overview.getByText('This knowledge base is processing.', { exact: true })).toHaveCount(0);
  await clickSettledClose(overview.getByRole('button', { name: 'Close knowledge base details', exact: true }));
  await expect(banner.getByText('Ready', { exact: true })).toBeVisible();
  await expect(banner).not.toContainText('Indexing may still be in progress.');
  const row = page.getByRole('row').filter({ has: listed });
  await expect(row.locator('.kb-name-cell').getByText('Ready', { exact: true })).toHaveCount(0);
  const count = api.calls.filter(call => call.path === endpoint && call.method === 'GET').length;
  await page.clock.runFor(9000);
  expect(api.calls.filter(call => call.path === endpoint && call.method === 'GET')).toHaveLength(count);
  expect(posts(api)).toHaveLength(1);
});
test('local/knowledge-base.creation.pending-detail',async({context,page})=>{const api=await start(context,page,a=>a.creation.result='pending');await draft(page);await submit(page);const open=page.getByRole('button',{name:'Open Created guide',exact:true});await expect(open).toBeVisible();await open.click();await expect(detail(page).getByText('Creation accepted. Saved details and indexed content are not available yet.',{exact:true})).toBeVisible();await expect(detail(page).getByRole('heading',{name:'Created guide',exact:true})).toBeVisible();expect(posts(api)).toHaveLength(1);});
test('local/knowledge-base.creation.operation-state',async({context,page})=>{const api=await start(context,page,a=>{a.creation.result='operation';});await draft(page);await submit(page);await expect(activity(page)).toContainText('accepted');await expect(activity(page)).toContainText('creation-1');const operation=api.knowledgeBaseOperations.get('creation-1')!;Object.assign(operation,{status:'failed',error:'Synthetic private diagnostic'});await activity(page).getByRole('button',{name:'Check creation status',exact:true}).click();await expect(activity(page)).toContainText('failed');await expect(activity(page)).toContainText('Knowledge base creation failed.');await expect(activity(page)).not.toContainText('Synthetic private diagnostic');expect(posts(api)).toHaveLength(1);});
test('local/knowledge-base.creation.uncertain',async({context,page})=>{const api=await start(context,page,a=>{a.creation.loseResponse=true;});await draft(page);await submit(page);await expect(panel(page).getByRole('button',{name:'Check creation status',exact:true})).toBeEnabled({timeout:1500});await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeDisabled();await expect(panel(page).locator('input[name="name"]')).toHaveValue('Created guide');await panel(page).getByRole('button',{name:'Check creation status',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('cannot be safely repeated');await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeDisabled();expect(posts(api)).toHaveLength(1);expect(api.knowledgeBases).toHaveLength(1);});
test('local/knowledge-base.creation.pending-context',async({context,page})=>{
 const api=await start(context,page);let hold=deferred();api.setBeforeRequest(async c=>{if(c.path===endpoint&&c.method==='POST')await hold.promise;});
 await draft(page,'Original tenant request');await submit(page);await expect(panel(page).locator('input[name="name"]')).toBeDisabled();await close(page);
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Configuration',exact:true}).click();await expect(activity(page)).toContainText('Original tenant request');hold.resolve();await expect(activity(page)).toContainText('Accepted');await expect(detail(page)).toHaveCount(0);await expect(page).toHaveURL(/configuration\/agents/);expect(posts(api)[0]!.headers.has('x-agentflow-scope-id')).toBe(false);
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Knowledge Bases',exact:true}).click();await expect(page.getByRole('button',{name:'Open Original tenant request',exact:true})).toBeVisible();
 hold=deferred();await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();await draft(page,'Later tenant request');await submit(page);await expect(panel(page).locator('input[name="name"]')).toBeDisabled();await close(page);await page.getByRole('button',{name:'Open Original tenant request',exact:true}).click();await expect(detail(page).getByRole('heading',{name:'Original tenant request',exact:true})).toBeVisible();hold.resolve();await expect(page.getByRole('region',{name:'Knowledge base creation activity',exact:true,includeHidden:true}).getByRole('article',{includeHidden:true}).filter({hasText:'Later tenant request'})).toContainText('Accepted');await expect(detail(page).getByRole('heading',{name:'Original tenant request',exact:true})).toBeVisible();
 await clickSettledClose(detail(page).getByRole('button',{name:'Close knowledge base details',exact:true}));hold=deferred();await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();await draft(page,'Scope-bound tenant request');await submit(page);await expect(panel(page).locator('input[name="name"]')).toBeDisabled();await close(page);
 await page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true}).click();const picker=page.locator('[data-acorn-popover-content]:visible');await picker.getByRole('combobox',{name:'Product',exact:true}).click();await page.getByRole('option',{name:'Connected product',exact:true}).click();await picker.getByRole('button',{name:'Apply context',exact:true}).click();await expect(page).toHaveURL(new RegExp(productId));hold.resolve();await expect(activity(page).getByRole('article').filter({hasText:'Scope-bound tenant request'})).toContainText('Accepted');await expect(detail(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'Open Scope-bound tenant request',exact:true})).toHaveCount(0);expect(posts(api).at(-1)!.headers.has('x-agentflow-scope-id')).toBe(false);
});

test('qa/knowledge-base.creation no-ID acceptance and legacy uncertainty preserve truthful outcomes',{ tag: '@viewport-matrix' }, async({context,page})=>{
 const api=await start(context,page); api.creation.operations=false;api.creation.result='ready';api.creation.loseResponse=true;await draft(page,'Legacy unknown');await submit(page);const check=panel(page).getByRole('button',{name:'Check creation status',exact:true});await expect(check).toBeEnabled();await check.click();await expect(panel(page).getByRole('alert')).toContainText('cannot be safely repeated');expect(posts(api)).toHaveLength(1);await close(page);await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();await expect(panel(page).locator('input[name="name"]')).toHaveValue('Legacy unknown');await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeDisabled();
 for(const width of viewportWidths([1600,390,320])){await page.setViewportSize({width,height:900});await check.scrollIntoViewIfNeeded();await expect(check).toBeInViewport();await expect(panel(page).getByRole('button',{name:'Close knowledge base creation',exact:true})).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:`${process.env.KB_SCREENSHOT_DIR}/creation-uncertain-${width}.png`});}
});

test('SDK 3 invalid creation receipt without a knowledge base ID stays uncertain and cannot replay',async({context,page})=>{const api=await start(context,page,a=>{a.creation.result='no-id';});await draft(page);await submit(page);await expect(panel(page).getByRole('alert')).toBeVisible();await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toBeDisabled();await panel(page).getByRole('button',{name:'Check creation status',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('cannot be safely repeated');expect(posts(api)).toHaveLength(1);});

for (const kind of ['files','website']) {
 test('local/knowledge-base.create.suggest-'+kind,async({context,page})=>{
  await start(context,page);
  const drawer=panel(page);
  const requests:string[]=[];
  await page.route('**/knowledge-bases/*preview*',async route=>{
   requests.push(route.request().postData()??'');
   await route.fulfill({json:{suggestions:{settings:{
    name:'Port Cedar dispatch',description:'Inbound manifest procedures',group:'Shipping',tags:['port','dispatch'],
    icon:'article',icon_color:'green',chunking_strategy:'recursive',chunk_size:800,overlap_percent:10,
   }}}});
  });
  if(kind==='files')await draft(page,'Dispatch handbook');
  else{
   await drawer.getByRole('radio',{name:'Website URL',exact:true}).press('Space');
   await drawer.getByRole('textbox',{name:'Website URL (required)',exact:true}).fill('example.com/dispatch');
  }
  expect(requests).toHaveLength(0);
  await drawer.getByRole('button',{name:'Suggest settings with AI'}).click();
  await expect(drawer.locator('textarea[name="description"]')).toHaveValue('Inbound manifest procedures');
  await expect(drawer.locator('input[name="name"]')).toHaveValue(kind==='files'?'Dispatch handbook':'Port Cedar dispatch');
  await expect(drawer.locator('select[name="visibility"]')).toHaveValue('private');
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatch(/suggest_settings(?:"\s+|=)true/);
  await openSettingsSection(drawer,'Ingestion and indexing settings');
  await openSettingsSection(drawer,'Ingestion');
  await expect(drawer.locator('[name="chunkOverlap"]')).toHaveValue('80');
 });
}
