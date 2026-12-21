import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installKnowledgeBases } from './knowledge-bases-fixture';
import { deferred } from '../fixtures/knowledge-bases-api';
import { clickSettledClose } from './drawer-actions';
const path = '/context/knowledge-bases';
const panel = (page: Page) => page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
const select = (page: Page, name = 'Alpha handbook') => page.getByRole('button', { name: `Open ${name}`, exact: true });
async function open(page: Page, name = 'Alpha handbook') { await page.goto(path);await select(page, name).click(); }
const close = (page: Page) => clickSettledClose(panel(page).getByRole('button', { name: 'Close knowledge base details', exact: true }));
test('local/knowledge-base.find-assess', async ({ page }) => {
 const api = await installKnowledgeBases(page);await open(page);
 await expect(page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]')).toHaveCount(1);
 await expect(panel(page).getByRole('heading', { name: 'Alpha handbook', exact: true })).toBeVisible();
 await expect(panel(page).getByRole('tab', { name: 'Overview', exact: true })).toHaveAttribute('aria-selected', 'true');
 await expect(panel(page).getByText('Policies', { exact: true })).toBeVisible();
 expect(api.calls.filter(c => c.url.searchParams.get('id') === 'alpha').map(c => c.url.searchParams.get('view'))).toEqual(['detail','files','content']);
});
test('local/knowledge-base.detail.loading', async ({ page }) => {
 const api=await installKnowledgeBases(page), pending=deferred();api.beforeView=async view=>{if(view==='detail')await pending.promise;};await open(page);
 await expect(panel(page).getByText('Loading knowledge base details…',{exact:true})).toBeVisible();await expect(panel(page).getByText('No description added',{exact:true})).toHaveCount(0);pending.resolve();await expect(panel(page).getByText('Policies',{exact:true})).toBeVisible();
});
test('local/knowledge-base.detail.error',async({page})=>{
 const api=await installKnowledgeBases(page);api.failures.set('detail:alpha',503);await open(page);
 await expect(panel(page).getByRole('alert')).toHaveText('Couldn’t load knowledge base details.');await expect(panel(page).getByRole('button',{name:'Retry',exact:true})).toBeVisible();await expect(panel(page).getByText('Policies',{exact:true})).toHaveCount(0);
});
test('local/knowledge-base.detail.retry',async({page})=>{
 const api=await installKnowledgeBases(page);api.failures.set('detail:alpha',503);await open(page);await expect(panel(page).getByRole('alert')).toBeVisible();api.failures.clear();api.details.get('alpha')!.description='Independent saved retry';
 await panel(page).getByRole('button',{name:'Retry',exact:true}).click();await expect(panel(page).getByText('Independent saved retry',{exact:true})).toBeVisible();expect(api.calls.filter(c=>c.url.searchParams.get('view')==='detail')).toHaveLength(2);
});
test('local/knowledge-base.detail.partial-read-error',async({page})=>{
 const api=await installKnowledgeBases(page);
 for (const failed of ['files','content']) {
   api.failures.clear();
   api.failures.set(`${failed}:alpha`,503);
   await open(page);
   await expect(panel(page).getByRole('alert')).toHaveText('Couldn’t load knowledge base content.');
   for (const tab of ['Files','Content','Overview']) {
     await panel(page).getByRole('tab',{name:tab,exact:true}).click();
     await expect(panel(page).getByRole('alert')).toHaveText('Couldn’t load knowledge base content.');
   }
   await panel(page).getByRole('button',{name:'Preview',exact:true}).click();
   const preview=page.locator('acorn-panel[label="Search preview"]');
   await expect(preview.getByRole('alert')).toHaveText('Couldn’t load knowledge base content.');
   await preview.getByRole('button',{name:/^(Close preview|Back to details)$/}).click();
   await expect(panel(page).getByRole('alert')).toHaveText('Couldn’t load knowledge base content.');
   await close(page);
 }
 api.failures.clear();await select(page).click();await expect(panel(page).getByText('Policies',{exact:true})).toBeVisible();
});
test('local/knowledge-base.detail.close',async({page})=>{
 await installKnowledgeBases(page);await page.goto(path);const search=page.getByRole('searchbox',{name:'Search knowledge bases',exact:true});await search.fill('Alpha');await select(page).click();await expect(panel(page).getByText('Policies',{exact:true})).toBeVisible();await panel(page).getByRole('tab',{name:'Files',exact:true}).click();await close(page);
 await expect(panel(page)).toHaveCount(0);await expect(search).toHaveValue('Alpha');await expect(select(page)).toBeFocused();await select(page).click();await expect(panel(page).getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');
});
test('local/knowledge-base.detail.switch',async({page})=>{
 await installKnowledgeBases(page);await open(page);await expect(panel(page).getByText('Policies',{exact:true})).toBeVisible();await panel(page).getByRole('tab',{name:'Files',exact:true}).click();await close(page);await select(page,'Beta support').press('Enter');await expect(panel(page).getByRole('heading',{name:'Beta support',exact:true})).toBeVisible();await expect(panel(page).getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');await expect(panel(page).getByText('Troubleshooting',{exact:true})).toBeVisible();
});
test('local/knowledge-base.overview.description',async({page})=>{
 const api=await installKnowledgeBases(page);api.details.get('alpha')!.description='';await open(page);await expect(panel(page).getByText('No description added',{exact:true})).toBeVisible();await close(page);api.details.get('alpha')!.description='Saved prose';await select(page).click();await expect(panel(page).getByText('Saved prose',{exact:true})).toBeVisible();await expect(panel(page).getByRole('textbox')).toHaveCount(0);
});
test('local/knowledge-base.overview.statistics',async({page})=>{
 const api=await installKnowledgeBases(page);await open(page);await expect(panel(page).getByRole('definition')).toContainText(['6','120','421']);await close(page);api.details.get('alpha')!.processingStats=null as never;await select(page).click();await expect(panel(page).getByRole('definition')).toContainText(['12','100','N/A']);
});
test('local/knowledge-base.overview.configuration',async({page})=>{
 const api=await installKnowledgeBases(page);api.details.get('alpha')!.group='';api.details.get('alpha')!.visibility='public';await open(page);
 for(const text of ['General','1000','pgvector','Public'])await expect(panel(page).getByText(text,{exact:true})).toBeVisible();
 await expect(panel(page).locator('dl > div').filter({has:page.getByText('Created',{exact:true})}).getByRole('definition')).toHaveText('Jan 1, 2026');
 await expect(panel(page).getByRole('button',{name:/Edit|Save/})).toHaveCount(0);
});
test('local/knowledge-base.overview.agent-usage',async({page})=>{
 const api=await installKnowledgeBases(page);await open(page);await expect(panel(page).getByText('Support assistant',{exact:true})).toBeVisible();await expect(panel(page).getByRole('link')).toHaveCount(0);await close(page);api.details.get('alpha')!.agents=[];await select(page).click();await expect(panel(page).getByText('Support assistant',{exact:true})).toHaveCount(0);
});
test('local/knowledge-base.detail.banners',async({page})=>{
 const api=await installKnowledgeBases(page);api.details.get('alpha')!.status='processing';api.details.get('alpha')!.requires_refresh=true;await open(page);
 await expect(panel(page).getByText('This knowledge base is processing.',{exact:true})).toBeVisible();await expect(panel(page).getByText('The saved settings require an index refresh.',{exact:true})).toBeVisible();await expect(panel(page).getByRole('button',{name:/Reindex|Refresh/})).toHaveCount(0);
});

test('KP02 root detail pane stays reachable at desktop and mobile widths',async({page})=>{
 await installKnowledgeBases(page);await page.setViewportSize({width:1600,height:1000});await open(page);await expect(panel(page).getByText('Policies',{exact:true})).toBeVisible();
 if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:`${process.env.KB_SCREENSHOT_DIR}/detail-wide.png`});
 await page.setViewportSize({width:320,height:568});await panel(page).getByRole('heading',{name:'Alpha handbook',exact:true}).scrollIntoViewIfNeeded();await expect(panel(page).getByRole('button',{name:'Close knowledge base details',exact:true})).toBeInViewport();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:`${process.env.KB_SCREENSHOT_DIR}/detail-narrow.png`});
 await page.keyboard.press('Escape');await expect(panel(page)).toHaveCount(0);await expect(select(page)).toBeFocused();
});
