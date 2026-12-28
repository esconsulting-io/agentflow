import{expect,test}from'@playwright/test';import{installUsage,openUsage,headline}from'./fixtures/usage';
async function openDiagnostics(page:import('@playwright/test').Page){await openUsage(page);await expect(headline(page)).toBeVisible();await page.getByRole('tab',{name:'Diagnostics',exact:true}).click();}
async function openAnalytics(page:import('@playwright/test').Page){await page.goto('/lab/analytics?tab=feedback');await expect(page.getByRole('heading',{name:'Analytics',exact:true,level:1})).toBeVisible();}
const region=(page:import('@playwright/test').Page,label:string)=>page.getByRole('region',{name:label,exact:true});
test('local/usage.diagnostics.open',async({page})=>{const api=await installUsage(page);await openDiagnostics(page);for(const label of ['Usage heatmap','Volume mix','Token mix'])await expect(region(page,label)).toBeVisible();await expect(region(page,'Feedback quality')).toHaveCount(0);const before=api.calls.length;await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(headline(page)).toBeVisible();expect(api.calls).toHaveLength(before);});
test('local/usage.heatmap.review',async({page})=>{await installUsage(page);await openDiagnostics(page);const table=page.getByRole('table',{name:'UTC usage heatmap',exact:true});await expect(page.getByRole('figure',{name:'Usage activity by UTC day and hour',exact:true})).toBeVisible();await page.getByRole('button', { name: 'Show all columns for UTC usage heatmap', exact: true }).click();
await expect(table.getByRole('columnheader')).toHaveText(['Day','UTC hour','Requests','Sub-agent calls','Tool calls','Active users','Intensity level']);await expect(table.getByRole('row').nth(1).locator('th,td')).toHaveText(['Mon','00:00','3','1','2','2','5']);});
test('local/usage.heatmap.inspect',async({page})=>{await installUsage(page);await openDiagnostics(page);const table=page.getByRole('table',{name:'UTC usage heatmap',exact:true});await expect(table.getByRole('row').nth(2).locator('th,td')).toHaveText(['Mon','01:00','0','0','0','0','0']);await expect(table.getByRole('button')).toHaveCount(0);await expect(table.getByRole('link')).toHaveCount(0);});
test('local/usage.heatmap.unavailable',async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'],{heatmap:undefined});await openDiagnostics(page);await expect(page.getByText('Usage heatmap unavailable.',{exact:true})).toBeVisible();await expect(page.getByRole('table',{name:'UTC usage heatmap',exact:true})).toHaveCount(0);await expect(region(page,'Volume mix')).toContainText('300');});
test('local/usage.heatmap.zero',async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'],{heatmap:[{day_of_week:0,day_label:'Mon',hour_utc:0,requests:0,tool_calls:0,sub_agent_calls:0,active_users:0}]});await openDiagnostics(page);await expect(page.getByText('No hourly activity yet.',{exact:true})).toBeVisible();await expect(page.getByRole('table',{name:'UTC usage heatmap',exact:true}).getByRole('row').nth(1).locator('th,td')).toHaveText(['Mon','00:00','0','0','0','0','0']);});
test('local/usage.volume.review',async({page})=>{await installUsage(page);await openDiagnostics(page);for(const value of ['300','120','2.5','100'])await expect(region(page,'Volume mix').getByText(value,{exact:true})).toBeVisible();});
test('local/usage.diagnostics.spacing uses Acorn gaps on desktop and phone', async ({ page }) => {
  await installUsage(page);
  await openDiagnostics(page);
  const volume = region(page, 'Volume mix');
  const tokens = region(page, 'Token mix');
  const gapDifference = (group: typeof volume, gap: 'heading' | 'peer') => group.evaluate((element, gap) => {
    const ruler = document.createElement('span');
    ruler.style.position = 'absolute';
    ruler.style.visibility = 'hidden';
    ruler.style.width = gap === 'heading' ? 'var(--acorn-space-md)' : 'var(--acorn-space-xl)';
    element.append(ruler);
    const expected = ruler.getBoundingClientRect().width;
    ruler.remove();
    const actual = gap === 'heading'
      ? element.querySelector('acorn-card')!.getBoundingClientRect().top - element.querySelector('h2')!.getBoundingClientRect().bottom
      : element.nextElementSibling!.getBoundingClientRect().top - element.getBoundingClientRect().bottom;
    return actual - expected;
  }, gap);

  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    for (const group of [volume, tokens]) {
      await expect(group.getByRole('heading', { level: 2 })).toBeVisible();
      await expect(group.locator('acorn-card').first()).toBeVisible();
      await expect.poll(() => gapDifference(group, 'heading')).toBeCloseTo(0, 0);
    }
    await expect.poll(() => gapDifference(volume, 'peer')).toBeCloseTo(0, 0);
  }
});
test('local/usage.volume.empty',async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'].totals,{tool_calls:0,sub_agent_calls:0,avg_tool_calls_per_sub_agent_call:null,requests_per_active_user:null});await openDiagnostics(page);await expect(page.getByText('No volume mix yet.',{exact:true})).toBeVisible();await expect(region(page,'Token mix')).toContainText('10,000');});
test('local/usage.feedback.review',async({page})=>{
  const api=await installUsage(page);
  await openDiagnostics(page);
  await expect(region(page,'Feedback quality')).toHaveCount(0);
  const reads=api.calls.length;
  await openAnalytics(page);
  const feedback=region(page,'Feedback quality');
  for(const [label,value] of [['Positive rate','50.0%'],['Feedback coverage','57.1%'],['Thumbs up','2'],['Thumbs down','2']]){
    await expect(feedback.getByRole('group',{name:label,exact:true}).getByText(value,{exact:true})).toBeVisible();
  }
  expect(api.calls).toHaveLength(reads);
});
test('local/usage.feedback.empty',async({page})=>{
  await installUsage(page);
  await page.route('**/demo/lab/conversations.json',route=>route.fulfill({json:[]}));
  await openAnalytics(page);
  const report=region(page,'Feedback report');
  await expect(report.getByRole('heading',{name:'No feedback in this period',exact:true})).toBeVisible();
  await expect(report.getByText('Choose a wider date range to look for feedback.',{exact:true})).toBeVisible();
  await expect(report.locator('[data-app-icon="concept.feedback"]')).toBeVisible();
  await expect(region(page,'Feedback quality')).toHaveCount(0);
});
test('local/usage.tokens.review',async({page})=>{const api=await installUsage(page);for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await openDiagnostics(page);for(const value of ['8,000','2,000','10,000'])await expect(region(page,'Token mix').getByText(value,{exact:true})).toBeVisible();}});
test('local/usage.tokens.empty',async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'].totals,{input_tokens:0,output_tokens:0,total_tokens:0});await openDiagnostics(page);await expect(page.getByText('No token usage yet.',{exact:true})).toBeVisible();await expect(region(page,'Volume mix')).toContainText('300');});
