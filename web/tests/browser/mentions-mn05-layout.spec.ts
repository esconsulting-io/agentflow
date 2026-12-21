import { expect, test } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { closeSearch, installMentionSearch, launchSearch, openSearch, runSearch, searchLauncher, searchSection, searchQuery } from './mentions-mn05-fixture';
import { mentionDeferred } from './mentions-fixture';
import { mentionPanel, openMention } from './mentions-mn02-fixture';
import { mentionEditor } from './mentions-mn03-fixture';
import { clickSettledClose } from './drawer-actions';
const shots=process.env.MENTIONS_SHOTS;

test('MN05 native keyboard search and passive long results fit wide, narrow, short and RTL panes',async({page})=>{
 const issues:string[]=[];page.on('pageerror',error=>issues.push(error.message));page.on('console',message=>{if(['warning','error'].includes(message.type()))issues.push(message.text());});
 const api=await installMentionSearch(page);api.search.response=()=>Array.from({length:5},(_,index)=>({id:`long-${index}`,name:`${index+1} 長い名前 ${'UnbrokenOptionName'.repeat(15)}`,subtitle:'Optional details with words that wrap in a narrow result.'}));
 await page.setViewportSize({width:1600,height:1000});await page.goto('/configuration/mentions');await openSearch(page);
 expect(await searchSection(page).locator('form').count()).toBe(1);expect(await page.locator('form form').count()).toBe(0);
 await expect(page.locator('acorn-panel[label="Mention test"]').getByRole('heading',{name:'Mention test',exact:true})).toBeFocused();
 const clear = searchSection(page).getByRole('button',{name:'Clear test query',exact:true});
 await searchQuery(page).fill('長い検索');
 await expect(clear).toBeVisible();
 await searchQuery(page).press('Tab');
 await expect(clear).toBeFocused();
 await page.keyboard.press('Tab');await expect(searchSection(page).getByRole('button',{name:'Search',exact:true})).toBeFocused();await page.keyboard.press('Enter');await expect(searchSection(page).getByRole('listitem')).toHaveCount(5);
 for(const [width,height]of [[1600,1000],[390,844],[390,400]]){
  await page.setViewportSize({width:width!,height:height!});await searchQuery(page).scrollIntoViewIfNeeded();await expect(searchQuery(page)).toBeInViewport();await expect(searchSection(page).getByRole('button',{name:'Search',exact:true})).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await searchSection(page).getByRole('listitem').last().scrollIntoViewIfNeeded();await expect(searchSection(page).getByRole('listitem').last()).toBeInViewport();
  if(shots){await mkdir(shots,{recursive:true});await page.screenshot({path:`${shots}/mn05-results-${width}-${height}.png`,animations:'disabled'});}
 }
 await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await searchQuery(page).fill('');await searchQuery(page).press('Enter');await expect(searchSection(page)).toContainText('Results for all options');await expect(searchQuery(page)).toBeFocused();await searchQuery(page).scrollIntoViewIfNeeded();if(shots)await page.screenshot({path:`${shots}/mn05-rtl.png`,animations:'disabled'});
 expect(api.writes).toHaveLength(0);await expect(searchSection(page).getByRole('list',{name:'Search results',exact:true}).getByRole('button')).toHaveCount(0);expect(issues).toEqual([]);
});

test('MN05 type switch and close discard pending reads and restore the latest launcher',async({page})=>{
 const api=await installMentionSearch(page),a=mentionDeferred(),b=mentionDeferred();Object.assign(api.data.providers[1]!,{generic_search_available:true});api.search.response=r=>[{id:`result-${r.id}`,name:r.id==='mt-priority-A'?'Old Priority option':'Current Account option'}];api.search.before=r=>r.id==='mt-priority-A'?a.promise:Promise.resolve();
 await page.setViewportSize({width:1600,height:1000});await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'old');await expect(searchSection(page).getByRole('status')).toContainText('Searching');
 await openSearch(page,'Account');await expect(searchQuery(page)).toHaveValue('');await runSearch(page,'current');await expect(searchSection(page)).toContainText('Current Account option');a.resolve();await expect(searchSection(page)).not.toContainText('Old Priority option');
 const result=searchSection(page).locator('[data-mention-option-id="result-mt-account-A"]');await expect(result).not.toHaveAttribute('data-mention-type-id',/.+/);await expect(result).not.toHaveAttribute('data-mention-type-key',/.+/);await expect(result).toHaveAttribute('data-mention-type','account');
 api.search.before=()=>b.promise;await searchQuery(page).fill('closing');await searchQuery(page).press('Enter');await expect(searchSection(page).getByRole('status')).toContainText('Searching');await searchQuery(page).press('Escape');await expect(searchSection(page)).toBeHidden();await expect(searchLauncher(page)).toBeFocused();await searchLauncher(page).press('Escape');await expect(mentionPanel(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'View Account details',exact:true})).toBeFocused();b.resolve();await openSearch(page,'Account');await expect(searchQuery(page)).toHaveValue('');await expect(searchSection(page).getByRole('listitem')).toHaveCount(0);expect(api.writes).toHaveLength(0);
});

test('MN05 provider failure remains distinct from unsupported and retry can restore search', async ({ page }) => {
  const api = await installMentionSearch(page);
  api.failure.add('providers');
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto('/configuration/mentions');
  await openMention(page);
  await expect(mentionPanel(page).getByRole('heading', { name: 'Priority', exact: true })).toBeFocused();
  await expect(searchLauncher(page)).toHaveCount(0);
  const providerError = page.getByRole('alert').filter({ hasText: 'Couldn’t load mention providers' });
  await expect(providerError).toBeVisible();

  api.failure.delete('providers');
  const [response] = await Promise.all([
    page.waitForResponse(candidate => new URL(candidate.url()).searchParams.get('view') === 'providers'),
    page.getByRole('button', { name: 'Retry mention providers', exact: true }).press('Enter'),
  ]);
  expect(response.ok()).toBe(true);
  await expect(providerError).toBeHidden();
  await launchSearch(page);
  expect(api.requests).toHaveLength(0);
});

test('MN05 only saved choices feed search before cancel and after confirmed save',async({page})=>{
 const api=await installMentionSearch(page);api.search.response=r=>((api.details[r.id]!.source_config as {options:{id:string;name:string}[]}).options).filter(option=>option.name.toLocaleLowerCase().includes(r.query.toLocaleLowerCase()));
 await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'low');await expect(searchSection(page)).toContainText('Low');await closeSearch(page);await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await mentionEditor(page).getByLabel('Choice 1 name',{exact:true}).fill('Draft only');await expect(searchSection(page)).toHaveCount(0);expect(api.requests).toHaveLength(1);await clickSettledClose(mentionEditor(page).getByRole('button',{name:'Close mention editor',exact:true}));await runSearch(page,'low');await expect(searchSection(page)).toContainText('Low');await expect(searchSection(page)).not.toContainText('Draft only');await closeSearch(page);
 await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await mentionEditor(page).getByLabel('Choice 1 name',{exact:true}).fill('Saved option');await mentionEditor(page).getByRole('button',{name:'Save',exact:true}).click();await launchSearch(page);await expect(searchQuery(page)).toHaveValue('');await expect(searchSection(page).getByRole('listitem')).toHaveCount(0);await runSearch(page,'saved');await expect(searchSection(page)).toContainText('Saved option');expect(api.writes).toHaveLength(1);expect(api.requests.map(r=>r.id)).toEqual(['mt-priority-A','mt-priority-A','mt-priority-A']);
});

test('MN05 context change fences old same-ID results and preserves new context identity',async({page})=>{
 const api=await installMentionSearch(page),held=mentionDeferred();api.search.response=r=>[{id:'same-option-id',name:r.context.includes('boreal')?'New Boreal option':'Old Atlas option'}];api.search.before=r=>r.context.includes('boreal')?Promise.resolve():held.promise;
 await page.setViewportSize({width:1600,height:1000});await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'old');
 const picker=page.getByRole('button',{name:/^Switch scope\. Current:/}).filter({visible:true});await picker.press('Enter');await page.getByRole('combobox',{name:'Product',exact:true}).click();await page.getByRole('option',{name:'Boreal',exact:true}).click();await page.getByRole('button',{name:'Apply context',exact:true}).click();await expect(picker).toHaveAccessibleName(/Boreal$/);await expect(mentionPanel(page)).toHaveCount(0);await openSearch(page);await runSearch(page,'new');await expect(searchSection(page)).toContainText('New Boreal option');held.resolve();await expect(searchSection(page)).not.toContainText('Old Atlas option');expect(api.requests[0]!.context).not.toBe(api.requests[1]!.context);expect(api.requests[1]!.id).toBe(api.requests[0]!.id);
});

test('MN05 shipped manual preview searches saved static choices and illustrative provider records',async({page})=>{
 const api=await installMentionSearch(page);await page.unroute('**/*mentions-preview*.json*');await page.goto('/configuration/mentions');await openSearch(page);await runSearch(page,'high');await expect(searchSection(page).getByRole('list',{name:'Search results',exact:true})).toContainText('High');await expect(searchSection(page).getByRole('listitem')).toHaveCount(1);await closeSearch(page);await clickSettledClose(mentionPanel(page).getByRole('button',{name:'Close mention details',exact:true}));await openSearch(page,'Account');await runSearch(page,'acme');await expect(searchSection(page).getByRole('list',{name:'Search results',exact:true})).toContainText('Acme Health');expect(api.requests).toHaveLength(0);expect(api.writes).toHaveLength(0);
});

test('MN05 narrow loading, error and empty feedback stay reachable with the retained query',async({page})=>{
 const api=await installMentionSearch(page),held=mentionDeferred();await page.setViewportSize({width:390,height:400});await page.goto('/configuration/mentions');await openSearch(page);api.search.before=()=>held.promise;
 try{await runSearch(page,'held');await expect(searchSection(page).getByRole('status')).toContainText('Searching');await searchSection(page).scrollIntoViewIfNeeded();await expect(searchQuery(page)).toBeInViewport();if(shots){await mkdir(shots,{recursive:true});await page.screenshot({path:`${shots}/mn05-loading-390.png`,animations:'disabled'});}}finally{held.resolve();}
 await expect(searchSection(page).getByRole('listitem')).toHaveCount(2);api.search.before=async()=>{};api.search.fail=true;await runSearch(page,'error');await expect(searchSection(page).getByRole('alert')).toContainText('Couldn’t search mention options');await searchSection(page).scrollIntoViewIfNeeded();await expect(searchSection(page).getByRole('alert')).toBeInViewport();await expect(searchQuery(page)).toHaveValue('error');if(shots)await page.screenshot({path:`${shots}/mn05-error-390.png`,animations:'disabled'});
 api.search.fail=false;api.search.response=()=>[];await runSearch(page,'');await expect(searchSection(page).getByRole('status')).toHaveText('No options found.');await searchSection(page).scrollIntoViewIfNeeded();await expect(searchSection(page).getByRole('status')).toBeInViewport();if(shots)await page.screenshot({path:`${shots}/mn05-empty-390.png`,animations:'disabled'});expect(api.writes).toHaveLength(0);
});
