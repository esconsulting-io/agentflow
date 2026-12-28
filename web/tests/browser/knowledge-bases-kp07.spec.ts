import { viewportWidths } from './viewport-lanes';
import {knowledgeBaseAction,chooseKnowledgeBaseAction} from './knowledge-bases-fixture';
import { expect,test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { connect } from './sdk-workspace-fixture';
import type { sdkApiFixture } from '../fixtures/sdk-agents-api';
import { deferred } from '../fixtures/knowledge-bases-api';
import { clickSettledClose } from './drawer-actions';
const id='90000000-0000-4000-8000-000000000071',otherId='90000000-0000-4000-8000-000000000072';
const endpoint='/api/v1/knowledge-bases';
const saved=(key=id,name='Refresh target')=>({id:key,name,description:'Saved description',group:'Guides',source_type:'website',file_count:2,chunk_count:30,updated_at:'2026-11-13T00:00:00Z',processing_status:'ready',requires_refresh:true});
type Api=ReturnType<typeof sdkApiFixture>;
const row=(p:Page,name='Refresh target')=>p.getByRole('row').filter({has:p.getByRole('button',{name:`Open ${name}`,exact:true})});
const refresh=(p:Page)=>knowledgeBaseAction(p,'Refresh target','Reindex');
const remove=(p:Page)=>knowledgeBaseAction(p,'Refresh target','Delete');
const activity=(p:Page)=>p.getByRole('region',{name:'Knowledge base row operations',exact:true});
const detail=(p:Page)=>p.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
const mutations=(a:Api,method:string)=>a.calls.filter(c=>c.method===method&&c.path.startsWith(endpoint+'/'));
async function open(context: Parameters<typeof connect>[0], page: Page) {
  const { api } = await connect(context, page, undefined, fixture => {
    fixture.knowledgeBases.push(saved(), saved(otherId, 'Other target'));
  });
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  await page.getByRole('navigation', { name: 'Product areas', exact: true }).getByRole('link', { name: 'Agent Context', exact: true }).click();
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Knowledge Bases', exact: true }).click();
  await expect(row(page).getByRole('button', { name: 'Actions for Refresh target', exact: true })).toBeVisible();
  await expect(refresh(page)).toBeEnabled();
  return api;
}
async function runRefresh(p:Page){await chooseKnowledgeBaseAction(p,'Refresh target','Reindex');await expect(activity(p)).toContainText('Refresh accepted');}

test('local/knowledge-base.index.refresh',async({context,page})=>{
 const api=await open(context,page);
 await page.getByRole('button',{name:'Open Refresh target',exact:true}).click();
 await expect(detail(page).getByText('Saved description',{exact:true})).toBeVisible();
 const before=api.calls.filter(c=>c.path===`${endpoint}/${id}`).length;
 api.knowledgeBases[0]!.description='Later saved description';
 await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await expect(detail(page)).toBeHidden();
 await runRefresh(page);
 const call=mutations(api,'POST')[0]!;
 expect(call.path).toBe(`${endpoint}/${id}/refresh`);
 expect(call.body).toEqual({});
 // Acceptance precedes the asynchronous status and list confirmation requests.
 await expect.poll(()=>api.calls.filter(c=>c.path===endpoint&&c.method==='GET').length).toBeGreaterThan(1);
 expect(api.calls.filter(c=>c.path===`${endpoint}/${id}`)).toHaveLength(before);
});
test('local/knowledge-base.index.pending',async({context,page})=>{const api=await open(context,page);await runRefresh(page);await expect(activity(page)).toContainText('queued');await expect(row(page)).toContainText('Refresh required');const job=api.knowledgeBaseRefreshJobs.get(id)!;for(const status of ['processing','completed','failed','cancelled']){Object.assign(job,{status,result:status==='completed'?{documents_indexed:2,chunks_indexed:30}:null,error:['failed','cancelled'].includes(status)?{code:'refresh_failed',message:'Refresh did not complete',retryable:true}:null});await activity(page).getByRole('button',{name:'Check refresh status',exact:true}).click();await expect(activity(page)).toContainText(status);}expect(mutations(api,'POST')).toHaveLength(1);});
test('local/knowledge-base.index.error-retry',async({context,page})=>{const api=await open(context,page);api.failures.set(`POST ${endpoint}/${id}/refresh`,403);await chooseKnowledgeBaseAction(page,'Refresh target','Reindex');await expect(activity(page)).toContainText('Synthetic failure');await expect(activity(page)).toContainText('Refresh target');await expect(refresh(page)).toBeEnabled();api.failures.clear();await runRefresh(page);expect(mutations(api,'POST').map(c=>c.path)).toEqual([`${endpoint}/${id}/refresh`,`${endpoint}/${id}/refresh`]);});
test('local/knowledge-base.index.busy',async({context,page})=>{const api=await open(context,page),hold=deferred();api.setBeforeRequest(async c=>{if(c.method==='POST'&&c.path.endsWith('/refresh'))await hold.promise;});await chooseKnowledgeBaseAction(page,'Refresh target','Reindex');await expect(refresh(page)).toBeDisabled();await expect(remove(page)).toBeDisabled();await expect(knowledgeBaseAction(page,'Other target','Reindex')).toBeEnabled();await refresh(page).evaluate((b:HTMLButtonElement)=>b.click());expect(mutations(api,'POST')).toHaveLength(1);await expect(activity(page)).toContainText('Refreshing');hold.resolve();await expect(activity(page)).toContainText('Refresh accepted');});
test('local/knowledge-base.index.confirmation-error',async({context,page})=>{const api=await open(context,page);api.failures.set(`GET ${endpoint}`,503);await runRefresh(page);await expect(activity(page)).toContainText('List confirmation failed');await expect(refresh(page)).toBeDisabled();api.failures.clear();await activity(page).getByRole('button',{name:'Check refresh status',exact:true}).click();await expect(activity(page)).not.toContainText('List confirmation failed');expect(mutations(api,'POST')).toHaveLength(1);});
test('local/knowledge-base.delete',async({context,page})=>{const api=await open(context,page);await page.getByRole('button',{name:'Open Refresh target',exact:true}).click();await expect(detail(page)).toBeVisible();await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await expect(detail(page)).toBeHidden();await removeRow(page);await expect(row(page)).toHaveCount(0);await expect(detail(page)).toHaveCount(0);await expect(page.getByRole('dialog')).toHaveCount(0);expect(mutations(api,'DELETE').map(c=>c.path)).toEqual([`${endpoint}/${id}`]);expect(api.knowledgeBases.map(r=>r.id)).toEqual([otherId]);});
test('local/knowledge-base.delete.error',async({context,page})=>{const api=await open(context,page);await page.getByRole('button',{name:'Open Refresh target',exact:true}).click();api.failures.set(`DELETE ${endpoint}/${id}`,403);await clickSettledClose(page.getByRole('button',{name:'Close knowledge base details',exact:true}));await expect(detail(page)).toBeHidden();await removeRow(page);await expect(activity(page)).toContainText('Synthetic failure');await expect(activity(page)).toContainText('Refresh target');await expect(row(page)).toBeVisible();await expect(remove(page)).toBeEnabled();expect(api.knowledgeBases).toHaveLength(2);api.failures.clear();await removeRow(page);await expect(row(page)).toHaveCount(0);});
test('local/knowledge-base.delete.busy',async({context,page})=>{const api=await open(context,page),hold=deferred();api.setBeforeRequest(async c=>{if(c.method==='DELETE')await hold.promise;});await removeRow(page);await expect(remove(page)).toBeDisabled();await expect(refresh(page)).toBeDisabled();await remove(page).evaluate((b:HTMLButtonElement)=>b.click());expect(mutations(api,'DELETE')).toHaveLength(1);await expect(activity(page)).toContainText('Deleting');hold.resolve();await expect(row(page)).toHaveCount(0);});
test('local/knowledge-base.delete.confirmation-error',async({context,page})=>{const api=await open(context,page);api.failures.set(`GET ${endpoint}`,503);await removeRow(page);await expect(activity(page)).toContainText('Delete accepted');await expect(activity(page)).toContainText('List confirmation failed');await expect(remove(page)).toBeDisabled();expect(api.knowledgeBases).toHaveLength(1);api.failures.clear();await activity(page).getByRole('button',{name:'Reconcile deletion',exact:true}).click();await expect(row(page)).toHaveCount(0);expect(mutations(api,'DELETE')).toHaveLength(1);});
test('qa/knowledge-base.row operations retain uncertain outcomes without duplicate writes',async({context,page})=>{
 const api=await open(context,page);api.lostResponses.add(`POST ${endpoint}/${id}/refresh`);await chooseKnowledgeBaseAction(page,'Refresh target','Reindex');const refreshCard=activity(page).getByRole('article').filter({hasText:'Refresh target'});await expect(refreshCard).toContainText('Outcome unknown');await expect(refresh(page)).toBeDisabled();await refreshCard.getByRole('button',{name:'Check refresh status',exact:true}).click();await expect(refreshCard).toContainText('No job identity was returned');expect(mutations(api,'POST')).toHaveLength(1);expect(api.knowledgeBaseRefreshJobs.size).toBe(1);
 api.lostResponses.add(`DELETE ${endpoint}/${otherId}`);await removeRow(page,'Other target');const deleteCard=activity(page).getByRole('article').filter({hasText:'Other target'});await expect(deleteCard).toContainText('Outcome unknown');await expect(knowledgeBaseAction(page,'Other target','Delete')).toBeDisabled();await deleteCard.getByRole('button',{name:'Reconcile deletion',exact:true}).click();await expect(deleteCard).toContainText('Delete accepted');await expect(row(page,'Other target')).toHaveCount(0);expect(mutations(api,'DELETE')).toHaveLength(1);expect(api.knowledgeBases.map(row=>row.id)).toEqual([id]);
});
test('qa/knowledge-base.delete preserves rejected pending rows and a newer selected detail',{ tag: '@viewport-matrix' }, async({context,page})=>{
 const api=await open(context,page);api.creation.result='pending';await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();const create=page.getByRole('dialog',{name:'Create Knowledge Base',exact:true});await create.getByLabel('Source files',{exact:true}).setInputFiles({name:'guide.txt',mimeType:'text/plain',buffer:Buffer.from('Pending source')});await create.getByRole('textbox',{name:'Name (required)',exact:true}).fill('Pending creation');await create.getByRole('button',{name:'Create knowledge base',exact:true}).click();const pending=()=>row(page,'Pending creation');await expect(pending()).toBeVisible();const createdId=String(api.knowledgeBases.at(-1)!.id);api.failures.set(`DELETE ${endpoint}/${createdId}`,403);await removeRow(page,'Pending creation');await expect(activity(page)).toContainText('Delete rejected');await expect(pending()).toBeVisible();api.failures.delete(`DELETE ${endpoint}/${createdId}`);await removeRow(page,'Pending creation');await expect(pending()).toHaveCount(0);
 const hold=deferred();api.setBeforeRequest(async c=>{if(c.method==='DELETE'&&c.path===`${endpoint}/${id}`)await hold.promise;});await removeRow(page);await expect(remove(page)).toBeDisabled();await page.getByRole('button',{name:'Open Other target',exact:true}).click();await expect(detail(page).getByRole('heading',{name:'Other target',exact:true})).toBeVisible();hold.resolve();await expect(row(page)).toHaveCount(0);await expect(detail(page).getByRole('heading',{name:'Other target',exact:true})).toBeVisible();
 for(const width of viewportWidths([1600,390,320])){await page.setViewportSize({width,height:900});await expect(detail(page).getByRole('button',{name:'Close knowledge base details',exact:true})).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:`${process.env.KB_SCREENSHOT_DIR}/row-operations-${width}.png`});}
});
async function removeRow(page:Page,name='Refresh target'){await chooseKnowledgeBaseAction(page,name,'Delete');await page.getByRole('alertdialog',{name:'Delete knowledge base?',exact:true}).getByRole('button',{name:'Delete knowledge base',exact:true}).click();}

test('canceling deletion returns focus to its row menu without a write', async ({ context, page }) => {
  const api = await open(context, page);
  const actions = page.getByRole('button', { name: 'Actions for Refresh target', exact: true });
  await actions.focus();await page.keyboard.press('Enter');
  const menu = page.getByRole('menu', { name: 'Actions for Refresh target', exact: true });
  await expect(menu).toBeFocused();
  await menu.press('End');
  await expect(menu.getByRole('menuitem', { name: 'Delete', exact: true })).toHaveAttribute('data-highlighted', '');
  await menu.press('Enter');
  await expect(page.getByRole('alertdialog',{name:'Delete knowledge base?',exact:true})).toBeVisible();
  await expect(page.getByRole('alertdialog',{name:'Delete knowledge base?',exact:true}).getByRole('button', { name: 'Cancel', exact: true })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('alertdialog',{name:'Delete knowledge base?',exact:true})).toHaveCount(0);await expect(actions).toBeFocused();
  expect(mutations(api, 'DELETE')).toHaveLength(0);
});
