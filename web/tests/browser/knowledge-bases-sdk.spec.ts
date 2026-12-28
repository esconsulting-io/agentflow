import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { connect } from './sdk-workspace-fixture';
import { productId } from '../fixtures/sdk-agents-api';
import { deferred } from '../fixtures/knowledge-bases-api';
import {kbCatalogWire} from '../fixtures/knowledge-base-catalog';
import {hierarchy} from '../fixtures/sdk-scope-directory';

const endpoint = '/api/v1/knowledge-bases';
const knowledgeBase = () => ({ id: '90000000-0000-4000-8000-000000000061', name: 'SDK knowledge base', description: 'Saved through Core', group: 'Support', file_count: 12, chunk_count: 210,
  updated_at: '2026-11-12T12:00:00Z', processing_status: 'completed', requires_refresh: false, available: false });
async function open(page: Page) {
  await page.getByRole('navigation', { name: 'Product areas', exact: true }).getByRole('link', { name: 'Agent Context', exact: true }).click();
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Knowledge Bases', exact: true }).click();
}

test('SDK knowledge-base catalog and content accept omitted optional response metadata',async({context,page})=>{
 const {api}=await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>{
  hierarchy(api);
  const row={...kbCatalogWire(),...knowledgeBase()};
  row.owner_scope.scope_id=productId;
  api.knowledgeBases.push(row);
  const read=api.fetcher;
  let initialDetail=true;
  api.fetcher=async(input,init)=>{
   const path=new URL(input instanceof Request?input.url:input).pathname;
   if(path.endsWith('/settings'))return Response.json({settings:{},user_id:'sdk-user',tenant_name:'sdk-tenant'});
   if(path.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'sdk-tenant',role:'member'}]);
   const response=await read(input,init);
   if(!response.ok||!path.includes(endpoint))return response;
   const data=await response.json();
   if(path.endsWith(endpoint))for(const item of data)delete item.description;
   else if(path.endsWith(`${endpoint}/${row.id}`)&&initialDetail){delete data.description;initialDetail=false;}
   else if(path.endsWith('/content'))delete data.page;
   return Response.json(data);
  };
 });
 await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();await open(page);
 await page.getByRole('button',{name:'Open SDK knowledge base',exact:true}).click();
 const detail=page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
 await expect(detail).toBeVisible();
 await expect.poll(()=>api.calls.some(call=>call.path.endsWith('/content'))).toBe(true);
 await expect(detail.getByText(/Loading/)).toHaveCount(0);
 await expect(detail.getByRole('alert')).toHaveCount(0);
});

test('sdk/knowledge-base.direct-signin returns to the requested live catalog',async({context,page})=>{
 const {api}=await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>api.knowledgeBases.push(knowledgeBase()),'/context/knowledge-bases');
 await expect(page.getByRole('table',{name:'Knowledge Bases',exact:true}).getByRole('rowheader').locator('[data-acorn-table-identity] > span:last-child')).toHaveText(['SDK knowledge base']);
 expect(new URL(page.url()).pathname).toBe('/context/knowledge-bases');
 expect(new URL(page.url()).searchParams.get('scopeId')).toBe(productId);
 expect(api.calls.find(call=>call.path===endpoint)?.headers.get('x-agentflow-scope-id')).toBe(productId);
 expect(api.calls.filter(call=>call.path.startsWith(endpoint)&&call.method!=='GET')).toEqual([]);
});

test('sdk/knowledge-base.home.open uses authenticated SDK listing including unavailable at the selected scope', async ({ context, page }) => {
  const demo: string[] = [];page.on('request', r => { if (r.url().includes('/demo/')) demo.push(r.url()); });
  const { api } = await connect(context, page, `provider=standalone&scopeType=product&scopeId=${productId}`, api => api.knowledgeBases.push(knowledgeBase()));
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();await open(page);
  const table = page.getByRole('table', { name: 'Knowledge Bases', exact: true });
  await expect(table.getByRole('rowheader').locator('[data-acorn-table-identity] > span:last-child')).toHaveText(['SDK knowledge base']);await expect(table.getByRole('row', { name: /SDK knowledge base/ }).getByText('Ready', { exact: true })).toHaveCount(0);
  const call = api.calls.find(c => c.path === endpoint)!;
  expect(new URLSearchParams(call.search).get('include_unavailable')).toBe('true');
  expect(call.headers.get('authorization')).toMatch(/^Bearer /);
  expect(call.headers.get('x-agentflow-scope-provider')).toBe('standalone');expect(call.headers.get('x-agentflow-scope-type')).toBe('product');expect(call.headers.get('x-agentflow-scope-id')).toBe(productId);
  expect(JSON.parse(call.headers.get('x-agentflow-scope-path')!)).toEqual([{ provider: 'standalone', scopeType: 'product', scopeId: productId }]);
  await page.getByRole('searchbox', { name: 'Search knowledge bases', exact: true }).fill('SDK');
  expect(api.calls.filter(c => c.path === endpoint)).toHaveLength(1);expect(demo).toEqual([]);
});

test('sdk/knowledge-base.home.open finds a knowledge base past the first 100', async ({ context, page }) => {
  await connect(context, page, `provider=standalone&scopeType=product&scopeId=${productId}`, api => {
    for (let index = 0; index < 120; index++) api.knowledgeBases.push({ ...knowledgeBase(), id: `b1000000-0000-4000-8000-${String(index).padStart(12, '0')}`, name: `Base ${index + 1}` });
    api.knowledgeBases.push(knowledgeBase());
  }, '/context/knowledge-bases');
  const table = page.getByRole('table', { name: 'Knowledge Bases', exact: true });
  await expect(table.getByRole('button', { name: 'Open Base 1', exact: true })).toBeVisible();
  await page.getByRole('searchbox', { name: 'Search knowledge bases', exact: true }).fill('SDK');
  await expect(table.getByRole('rowheader').locator('[data-acorn-table-identity] > span:last-child')).toHaveText(['SDK knowledge base']);
});

test('sdk/knowledge-base.list.error retains rejected reads and recovers by a fresh tenant read', async ({ context, page }) => {
  const { api } = await connect(context, page, undefined, api => { api.knowledgeBases.push(knowledgeBase());api.failures.set(`GET ${endpoint}`, 403); });
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();await open(page);
  await expect(page.getByRole('alert')).toHaveText('Couldn’t load knowledge bases.');
  api.failures.clear();api.knowledgeBases[0]!.name = 'Authoritative SDK retry';const pending = deferred();
  api.setBeforeRequest(async call => { if (call.path === endpoint) await pending.promise; });
  await page.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect(page.getByRole('searchbox', { name: 'Search knowledge bases', exact: true })).toBeDisabled();pending.resolve();
  await expect(page.getByRole('rowheader').locator('[data-acorn-table-identity] > span:last-child')).toHaveText(['Authoritative SDK retry']);
  const call = api.calls.filter(c => c.path === endpoint).at(-1)!;expect(call.headers.has('x-agentflow-scope-id')).toBe(false);expect(call.headers.has('x-agentflow-scope-path')).toBe(false);
});

test('sdk/knowledge-base.find-assess reads saved detail, files and the first content page through the SDK',async({context,page})=>{
 const {api}=await connect(context,page,undefined,api=>{
  api.knowledgeBases.push({...kbCatalogWire(),...knowledgeBase(),owner_scope:null,scope_relation:'tenant',chunk_size:1200,vector_db_type:'pgvector',created_at:'2026-11-01T00:00:00Z',agents:[{id:'sdk-coordinator',name:'SDK coordinator'}],processing_stats:{total_characters:1200,total_words:240,avg_chunk_size:222.7,pdf_images_skipped:true}});const fallback=api.fetcher;api.fetcher=async(input,init)=>{const path=new URL(String(input)).pathname;if(path.endsWith('/settings'))return Response.json({settings:{},user_id:'sdk-user',tenant_name:'sdk-tenant'});if(path.endsWith('/standalone/access/tenants'))return Response.json([{tenant:'sdk-tenant',role:'admin'}]);return fallback(input,init);};
 });
 await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();await open(page);await expect(page.getByRole('rowheader').locator('[data-acorn-table-identity] > span:last-child')).toHaveText(['SDK knowledge base']);
 api.knowledgeBases[0]!.description='Saved detail read independently';await page.getByRole('button',{name:'Open SDK knowledge base',exact:true}).click();
 const detail=page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');await expect(detail.getByText(/PDF images were skipped/)).toBeVisible();await expect(detail.locator('dl > div').filter({has:page.locator('dt',{hasText:/^Description$/})}).first().getByRole('definition')).toHaveText('Saved detail read independently');await expect(detail.getByRole('definition')).toContainText(['12','210','223']);await expect(detail.getByRole('region',{name:'Knowledge base availability',exact:true}).getByText('SDK coordinator',{exact:true})).toBeVisible();
 const calls=api.calls.filter(c=>c.path.startsWith(endpoint+'/'));
 const id=String(api.knowledgeBases[0]!.id);
 expect(calls.map(c=>c.path.split('/').at(-1)).sort()).toEqual(expect.arrayContaining([id,'files','content']));
 expect(new URLSearchParams(calls.find(c=>c.path.endsWith('/content'))!.search).get('page')).toBe('1');
 expect(calls.every(c=>c.method==='GET')).toBe(true);
});
