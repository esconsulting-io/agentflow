import { expect, test } from '@playwright/test';
import { mentionDeferred } from './mentions-fixture';
import { mentionPanel, openMention } from './mentions-mn02-fixture';
import { installMentionSearch, openSearch, runSearch, searchLauncher, searchSection, searchQuery } from './mentions-mn05-fixture';
async function start(page: Parameters<typeof openSearch>[0]) { const api=await installMentionSearch(page);await page.goto('/configuration/mentions');await openSearch(page);return api; }

test('local/mention.search.eligibility', async ({page}) => {
  const api=await start(page);await expect(searchSection(page)).toBeVisible();
  for(const disabled of ['callback','enabled','provider','generic']) {
    Object.assign(api.data.host,{canSearch:disabled!=='callback'});api.details['mt-priority-A']!.is_enabled=disabled!=='enabled';api.details['mt-priority-A']!.provider_key=disabled==='provider'?'missing':'static';Object.assign(api.data.providers[0]!,{generic_search_available:disabled!=='generic'});
    await page.reload();await openMention(page);await expect(mentionPanel(page).getByRole('heading',{name:'Priority',exact:true})).toBeVisible();await expect(searchLauncher(page)).toHaveCount(0);
  }
  Object.assign(api.data.host,{canSearch:true,canManageTenant:false});api.details['mt-priority-A']!.is_enabled=true;api.details['mt-priority-A']!.provider_key='static';Object.assign(api.data.providers[0]!,{generic_search_available:undefined});await page.reload();await openSearch(page);await expect(searchSection(page)).toBeVisible();expect(api.requests).toHaveLength(0);
});
test('local/mention.search.query', async ({page}) => {
  const api=await start(page);await searchQuery(page).fill('  café & <sample>  ');await expect(searchQuery(page)).toHaveValue('  café & <sample>  ');expect(api.requests).toHaveLength(0);await searchSection(page).getByRole('button',{name:'Clear test query',exact:true}).click();await expect(searchQuery(page)).toHaveValue('');await expect(searchQuery(page)).toBeFocused();expect(api.requests).toHaveLength(0);await expect(searchSection(page).getByText('No options found.',{exact:true})).toHaveCount(0);
});
test('local/mention.search.loading', async ({page}) => {
  const api=await start(page);await runSearch(page,'alpha');await expect(searchSection(page)).toContainText('Alpha');const held=mentionDeferred();api.search.before=()=>held.promise;
  try {await searchQuery(page).fill('beta');await searchQuery(page).press('Enter');await expect(searchSection(page).getByRole('status')).toContainText('Searching');await expect(searchSection(page).locator('[data-mention-option-id]')).toHaveCount(0);await expect(searchSection(page).getByText('No options found.',{exact:true})).toHaveCount(0);await expect(searchSection(page).getByRole('button',{name:'Searching',exact:true})).toBeDisabled();expect(api.requests[1]?.query).toBe('beta');}finally{held.resolve();}
});
test('local/mention.search.test', async ({page}) => {
  const api=await start(page);await runSearch(page,'alpha');await expect(searchSection(page).getByRole('list',{name:'Search results',exact:true})).toContainText('Alpha');await expect(searchSection(page)).toContainText('First option');await expect(searchSection(page).locator('[data-mention-option-id]')).toHaveCount(2);expect(api.requests).toEqual([{id:'mt-priority-A',query:'alpha',limit:'5',context:api.requests[0]!.context,method:'GET'}]);expect(api.requests[0]!.context).toContain('customer-success');expect(api.writes).toHaveLength(0);await runSearch(page,'');await expect(searchSection(page)).toContainText('Results for all options');expect(api.requests[1]!.query).toBe('');
});
test('local/mention.search.empty', async ({page}) => {
  const api=await start(page);api.search.response=()=>[];await expect(searchSection(page).getByText('No options found.',{exact:true})).toHaveCount(0);await runSearch(page,'absent');await expect(searchSection(page).getByRole('status')).toHaveText('No options found.');await expect(searchSection(page).getByRole('alert')).toHaveCount(0);await expect(searchSection(page).locator('[data-mention-option-id]')).toHaveCount(0);
});
test('local/mention.search.error', async ({page}) => {
  const api=await start(page);api.search.fail=true;await runSearch(page,'failed');await expect(searchSection(page).getByRole('alert')).toContainText('Couldn’t search mention options');await expect(searchSection(page).getByText('No options found.',{exact:true})).toHaveCount(0);await expect(searchSection(page).locator('[data-mention-option-id]')).toHaveCount(0);api.search.fail=false;api.search.response=()=>[{id:'malformed',name:null}];await runSearch(page,'malformed');await expect(searchSection(page).getByRole('alert')).toContainText('Couldn’t search mention options');await expect(searchSection(page).getByText('No options found.',{exact:true})).toHaveCount(0);expect(api.writes).toHaveLength(0);
});
test('local/mention.search.retry', async ({page}) => {
  const api=await start(page);api.search.fail=true;await runSearch(page,'first');await expect(searchSection(page).getByRole('alert')).toBeVisible();await runSearch(page,'again');await expect(searchSection(page).getByRole('alert')).toBeVisible();api.search.fail=false;api.search.response=()=>[{id:'retry-option',name:'Recovered'}];await runSearch(page,'current');await expect(searchSection(page)).toContainText('Recovered');await expect(searchSection(page).getByRole('alert')).toHaveCount(0);expect(api.requests.map(r=>r.query)).toEqual(['first','again','current']);
});
test('local/mention.search.results-identity', async ({page}) => {
  const api=await start(page);api.search.response=()=>[{id:'option-not-type',name:'<img src=x onerror=alert(1)>',subtitle:'  Saved subtitle  '}];await runSearch(page,'identity');const result=searchSection(page).locator('[data-mention-option-id="option-not-type"]');await expect(result).toHaveAttribute('data-mention-type-id','mt-priority-A');await expect(result).toHaveAttribute('data-mention-type-key','priority');await expect(result).toHaveAttribute('data-mention-type','priority');await expect(result).toHaveAttribute('data-mention-system','dynamic');await expect(result).toContainText('<img src=x onerror=alert(1)>');await expect(searchSection(page).locator('img,a')).toHaveCount(0);await expect(result.getByRole('button')).toHaveCount(0);await result.click();expect(api.writes).toHaveLength(0);await expect(page).toHaveURL(/\/configuration\/mentions/);
});
test('local/mention.search.stale', async ({page}) => {
  const api=await start(page),a=mentionDeferred(),b=mentionDeferred();api.search.response=r=>[{id:r.query,name:`Result ${r.query}`}];api.search.before=r=>r.query==='alpha'?a.promise:b.promise;
  try {await runSearch(page,'alpha');await searchQuery(page).fill('beta');await searchQuery(page).press('Enter');await expect.poll(()=>api.requests.length).toBe(2);b.resolve();await expect(searchSection(page)).toContainText('Result beta');a.resolve();await expect(searchSection(page)).not.toContainText('Result alpha');await expect(searchSection(page)).toContainText('Result beta');}finally{a.resolve();b.resolve();}
});
test('local/mention.search.changed-query', async ({page}) => {
  const api=await start(page);await runSearch(page,'alpha');await expect(searchSection(page)).toContainText('Results for “alpha”');await searchQuery(page).fill('beta');await expect(searchSection(page)).toContainText('Results for “alpha”');await expect(searchSection(page)).not.toContainText('Results for “beta”');expect(api.requests).toHaveLength(1);await searchQuery(page).press('Enter');await expect(searchSection(page)).toContainText('Results for “beta”');expect(api.requests).toHaveLength(2);
});
