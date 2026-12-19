import{expect,test}from'@playwright/test';
import{installUsage,openUsage,headline}from'./fixtures/usage';
const families=[{id:'user',label:'By user',array:'by_user',identity:'User'},{id:'agent',label:'By agent',array:'by_agent',identity:'Agent'}]as const;
async function openPeople(page:import('@playwright/test').Page){await openUsage(page);await expect(headline(page)).toBeVisible();await page.getByRole('tab',{name:'People & agents',exact:true}).click();}

test('a narrow people report keeps the sorted field and can restore hidden metrics', async ({ page }) => {
  await installUsage(page);
  await page.setViewportSize({ width: 1000, height: 900 });
  await openPeople(page);
  const table = page.getByRole('table', { name: 'By user', exact: true });
  const reveal = page.getByRole('button', { name: 'Show all columns for By user', exact: true });
  await expect(table).toBeVisible();
  await expect(reveal).toBeVisible();
  await reveal.press('Enter');
  await expect(reveal).toHaveAttribute('aria-pressed', 'true');
  const principal = table.getByRole('columnheader', { name: 'Principal', exact: true });
  await principal.getByRole('button').click();
  await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  await reveal.press('Enter');
  await expect(principal).toHaveAttribute('aria-sort', 'ascending');
  await expect(table.getByRole('columnheader', { name: 'Requests', exact: true })).toBeVisible();
  const latency = table.getByRole('columnheader', { name: 'Avg latency', exact: true });
  await expect(latency).toBeHidden();
  await page.getByRole('button', { name: 'Show all columns for By user', exact: true }).press('Enter');
  await expect(latency).toBeVisible();
});

function people(n:number){return Array.from({length:n},(_,i)=>({user_id:`user-${i.toString().padStart(2,'0')}`,principal_type:'human',agent_id:`agent-${i.toString().padStart(2,'0')}`,agent_name:`Agent ${i.toString().padStart(2,'0')}`,requests:n===3?[100,2,10][i]:i+1,conversations:2,tool_calls:3,failed_requests:1,avg_request_duration_ms:850}));}
for(const f of families){
 test(`local/usage.people.${f.id}.review`,async({page})=>{await page.setViewportSize({width:1600,height:900});const api=await installUsage(page);for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await openPeople(page);const table=page.getByRole('table',{name:f.label,exact:true});await expect(table).toBeVisible();await expect(table.getByRole('columnheader',{name:f.identity,exact:true})).toBeVisible();if(presentation==='scoped')await expect(table.getByRole('columnheader',{name:'Avg latency',exact:true})).toBeVisible();else await expect(table.getByRole('columnheader',{name:'Avg latency',exact:true})).toHaveCount(0);await expect(table.getByRole('link')).toHaveCount(0);await expect(table.getByRole('button',{name:/View usage|Edit cap/})).toHaveCount(0);}});
 test(`local/usage.people.${f.id}.sort`, async ({ page }) => {
  await page.setViewportSize({ width: 1000, height: 900 });
  const api = await installUsage(page);
  Object.assign(api.records.metrics['30d'], { [f.array]: people(3) });
  await openPeople(page);
  const table = page.getByRole('table', { name: f.label, exact: true });
  const labels = [f.identity, ...(f.id === 'user' ? ['Principal'] : []), 'Requests', 'Failed', 'Chats', 'Tool calls', 'Avg latency'];
  const reveal = page.getByRole('button', { name: `Show all columns for ${f.label}`, exact: true, pressed: false });
  await expect(reveal).toBeVisible();
  await reveal.press('Enter');
  await expect(table.getByRole('columnheader')).toHaveCount(labels.length);
  for (const name of labels) {
   const header = table.getByRole('columnheader', { name, exact: true });
   const button = header.getByRole('button');
   await button.click();
   await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
   await expect(header).toHaveAttribute('aria-sort', 'ascending');
   await button.click();
   await page.getByRole('menuitem', { name: 'Sort descending', exact: true }).click();
   await expect(header).toHaveAttribute('aria-sort', 'descending');
   await button.click();
   await page.getByRole('menuitem', { name: 'Clear sorting', exact: true }).click();
   await expect(header).not.toHaveAttribute('aria-sort');
  }
  await table.getByRole('button', { name: 'Requests sorting', exact: true }).click();
  await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
  await expect(table.getByRole('row').nth(1)).toContainText(f.id === 'user' ? 'user-01' : 'Agent 01');
 });
 test(`local/usage.people.${f.id}.page`,async({page})=>{const api=await installUsage(page);for(const n of [20,21,41]){Object.assign(api.records.metrics['30d'],{[f.array]:people(n)});await openPeople(page);const section=page.getByRole('region',{name:f.label,exact:true}),table=section.getByRole('table');await expect(table.getByRole('row')).toHaveCount(21);if(n===20){await expect(section.getByRole('button',{name:'Next',exact:true})).toHaveCount(0);continue;}await section.getByRole('button',{name:'Next',exact:true}).click();await expect(table.getByRole('row')).toHaveCount(Math.min(n-20,20)+1);if(n>40)await section.getByRole('button',{name:'Last',exact:true}).click();else await expect(section.getByRole('button',{name:'Last',exact:true})).toBeDisabled();await expect(section.getByRole('button',{name:'Next',exact:true})).toBeDisabled();await section.getByRole('button',{name:'Previous',exact:true}).click();if(n>40)await section.getByRole('button',{name:'First',exact:true}).click();else await expect(section.getByRole('button',{name:'First',exact:true})).toBeDisabled();await expect(section.getByRole('button',{name:'Previous',exact:true})).toBeDisabled();}api.records.host.presentation='package';await page.reload();await page.getByRole('tab',{name:'People & agents',exact:true}).click();await expect(page.getByRole('table',{name:f.label,exact:true}).getByRole('row')).toHaveCount(42);});
}
test('local/usage.people.open',async({page})=>{const api=await installUsage(page);await openPeople(page);for(const f of families)await expect(page.getByRole('table',{name:f.label,exact:true})).toBeVisible();const before=api.calls.length;await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(headline(page)).toBeVisible();expect(api.calls).toHaveLength(before);});
test('local/usage.people.labels',async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'],{by_user:[{...people(1)[0],user_id:null,principal_type:'service'},{...people(1)[0],user_id:null,principal_type:'human'}],by_agent:[{...people(1)[0],agent_id:'id-only',agent_name:null},{...people(1)[0],agent_id:null,agent_name:null}]});await openPeople(page);await expect(page.getByRole('table',{name:'By user',exact:true}).getByText('Unattributed',{exact:true})).toHaveCount(2);await expect(page.getByRole('table',{name:'By agent',exact:true})).toContainText('id-only');await expect(page.getByRole('table',{name:'By agent',exact:true})).toContainText('Unattributed');api.records.host.presentation='package';await page.reload();await page.getByRole('tab',{name:'People & agents',exact:true}).click();await expect(page.getByRole('table',{name:'By user',exact:true})).toContainText('service');await expect(page.getByRole('table',{name:'By agent',exact:true})).toContainText('Unassigned');});
