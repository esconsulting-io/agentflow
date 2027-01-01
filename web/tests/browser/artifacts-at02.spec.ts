import { expectFocusFill } from './focus-fill';
import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import {installArtifacts,openArtifacts,typesTable,artifactSearch} from './artifacts-fixture';
import {artifactDeferred} from '../fixtures/artifacts-api';
import { clickSettledClose } from './drawer-actions';
const panel=(page:import('@playwright/test').Page)=>page.locator('acorn-panel[label="Artifact type details"]');
const artifactPreview = (page: import('@playwright/test').Page) => panel(page).getByRole('region', { name: 'Artifact example', exact: true });
const detailsRail = (page: import('@playwright/test').Page) => panel(page).getByRole('complementary', { name: 'Artifact details', exact: true });
const textSpec={version:1,sections:[{key:'summary',title:'Summary',fields:[{key:'title',label:'Title',kind:'text'}]}]};
async function select(page:import('@playwright/test').Page,name='Quarterly brief'){await page.getByRole('button',{name:`View ${name} details`,exact:true}).click();}
test('local/artifact-type.detail.open',async({page})=>{const api=await installArtifacts(page);await openArtifacts(page);await select(page);await expect(panel(page)).toBeVisible({timeout:2000});await expect(panel(page).getByRole('heading',{name:'Quarterly brief',exact:true})).toBeVisible();expect(api.calls.find(c=>c.view==='type')?.url.searchParams.get('id')).toBe('type-user');expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('artifact header titles keep programmatic focus while actions show a keyboard focus fill',{ tag: '@viewport-matrix' }, async({page})=>{
 await installArtifacts(page);
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:900});
  await openArtifacts(page);
  await select(page);
  const title=panel(page).getByRole('heading',{name:'Quarterly brief',exact:true});
  const close=panel(page).getByRole('button',{name:'Close artifact details',exact:true});
  await expect(title).toBeVisible();
  await page.keyboard.press('Tab');
  await title.focus();
  await expect(title).toBeFocused();
  await expect(title).toHaveCSS('outline-style','none');
  await page.keyboard.press('Tab');
  await expect(close).toBeFocused();
  await expectFocusFill(close);
  await page.keyboard.press('Enter');
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByRole('button',{name:'View Quarterly brief details',exact:true})).toBeFocused();
 }
});
test('local/artifact-type.detail.loading',async({page})=>{const api=await installArtifacts(page),hold=artifactDeferred();api.beforeRead=view=>view==='type'?hold.promise:Promise.resolve();await openArtifacts(page);await select(page);await expect(panel(page).getByRole('status')).toContainText('Loading artifact type…',{timeout:2000});await expect(typesTable(page)).toBeVisible();hold.resolve();await expect(panel(page)).toContainText('Summarize renewal risks.');});
test('local/artifact-type.detail.error',async({page})=>{const api=await installArtifacts(page);api.failures.set('type',503);await openArtifacts(page);await select(page);await expect(panel(page).getByRole('alert')).toContainText('Couldn’t load artifact type.',{timeout:2000});await expect(panel(page).getByRole('button',{name:'Close artifact details',exact:true})).toBeVisible();});
test('local/artifact-type.detail.reopen',async({page})=>{const api=await installArtifacts(page);api.failures.set('type',503);await openArtifacts(page);await select(page);await expect(panel(page).getByRole('alert')).toBeVisible({timeout:2000});await clickSettledClose(panel(page).getByRole('button',{name:'Close artifact details',exact:true}));api.failures.clear();await select(page);await expect(panel(page)).toContainText('Summarize renewal risks.');});
test('artifact drawer shows the description and preview with a responsive details rail', { tag: '@viewport-matrix' }, async ({ page }, info) => {
  await installArtifacts(page);
  for (const width of viewportWidths([1440, 390])) {
    await page.setViewportSize({ width, height: 844 });
    await openArtifacts(page);
    await select(page, 'Records table');
    const drawer = panel(page);
    const description = drawer.getByText('Inspect account records.', { exact: true });
    const preview = artifactPreview(page);
    const stage = drawer.locator('acorn-split-layout.artifact-preview-context');
    const rail = detailsRail(page);

    await expect(drawer.getByRole('heading', { name: 'Description', exact: true })).toBeVisible();
    await expect(description).toBeVisible();
    await expect(drawer.getByRole('heading', { name: 'Preview', exact: true })).toBeVisible();
    await expect(preview.getByRole('table')).toBeVisible();
    await expect(rail.getByRole('heading', { name: 'Details', exact: true })).toBeVisible();
    await expect(rail.getByRole('term')).toHaveText(['Status', 'Source', 'Display mode']);
    await expect(rail.getByRole('definition')).toHaveText(['Available', 'System', 'Panel']);
    await expect(drawer.getByRole('tablist')).toHaveCount(0);
    for (const action of ['Preview artifact', 'Delete', 'Archive']) {
      await expect(drawer.getByRole('button', { name: action, exact: true })).toHaveCount(0);
    }
    await expect.poll(async () => {
      const [descriptionBox, previewBox, railBox] = await Promise.all([description.boundingBox(), stage.boundingBox(), rail.boundingBox()]);
      if (!descriptionBox || !previewBox || !railBox || previewBox.y <= descriptionBox.y) return false;
      return width >= 1440
        ? previewBox.x + previewBox.width <= railBox.x
        : Math.abs(previewBox.x - railBox.x) <= 16 && railBox.y >= previewBox.y + previewBox.height;
    }).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    if (process.env.ARTIFACTS_SHOTS) await drawer.screenshot({ path: info.outputPath(`artifact-detail-${width}.png`) });
  }
});
test('local/artifact-type.detail.technical-details', async ({ page }) => {
  await installArtifacts(page);
  await openArtifacts(page);
  await select(page, 'Records table');

  const details = detailsRail(page);
  const disclosure = details.locator('acorn-disclosure summary');
  await expect(disclosure).toHaveAccessibleName('Technical details');
  await expect(details.getByRole('definition')).toHaveText(['Available', 'System', 'Panel']);

  await disclosure.press('Enter');
  await expect(details.getByRole('definition')).toHaveText([
    'Available', 'System', 'Panel', 'records_table', 'table',
    'Draft', 'Generating', 'Yes', 'open',
  ]);
  await disclosure.press('Space');
  await expect(details.getByText('records_table', { exact: true })).toBeHidden();
  await expect(disclosure).toBeFocused();
});
test('local/artifact-type.preview.example-data',async({page})=>{const api=await installArtifacts(page);Object.assign(api.types[1],{example_data:{title:'data wins'},example_content:{title:'content loses'},render_spec:textSpec});await openArtifacts(page);await select(page);await expect(artifactPreview(page)).toContainText('data wins',{timeout:2000});await expect(artifactPreview(page)).not.toContainText('content loses');expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/artifact-type.preview.example-content',async({page})=>{const api=await installArtifacts(page);Object.assign(api.types[1],{example_content:{title:'content wins'},render_spec:textSpec});await openArtifacts(page);await select(page);await expect(artifactPreview(page)).toContainText('content wins',{timeout:2000});});
test('local/artifact-type.preview.local-example',async({page})=>{const api=await installArtifacts(page);api.types[1].name='account_health';await openArtifacts(page);await select(page);await expect(artifactPreview(page)).toContainText('Example account',{timeout:2000});});
test('local/artifact-type.preview.missing',async({page})=>{await installArtifacts(page);await openArtifacts(page);await select(page);await expect(artifactPreview(page)).toContainText('No example content is registered for this artifact type.',{timeout:2000});});
test('local/artifact-type.preview renders a Records table sample and clears it when the type changes', async ({ page }) => {
  const api = await installArtifacts(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await openArtifacts(page);
  await select(page, 'Records table');
  const preview = artifactPreview(page);
  const table = preview.getByRole('table');
  await expect(table.getByRole('columnheader', { name: 'Account' })).toBeVisible();
  await expect(table.getByRole('rowheader', { name: 'Juniper Labs', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Show all columns for Upcoming account renewals table', exact: true }).click();
  await expect(table.getByRole('row', { name: /Harbor Supply.*April 23.*In review/ })).toBeVisible();
  expect(api.calls.filter(call => call.view === 'type').map(call => call.url.searchParams.get('id'))).toEqual(['type-system']);
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(table.getByRole('rowheader', { name: 'Juniper Labs', exact: true })).toBeVisible();
  await clickSettledClose(panel(page).getByRole('button', { name: 'Close artifact details', exact: true }));
  await select(page);

  await expect(preview.getByText('No example content is registered for this artifact type.')).toBeVisible();
  await expect(table).toHaveCount(0);
});

test('local/artifact-type.preview renders sample report content through the chat report viewer', async ({ page }) => {
  const api = await installArtifacts(page);
  Object.assign(api.types[0], { name: 'report', label: 'Report' });
  await openArtifacts(page);
  await select(page, 'Report');
  const preview = artifactPreview(page);
  await expect(preview.getByRole('heading', { name: 'Renewal outlook', exact: true })).toBeVisible();
  await expect(preview.getByText(/Forty-five accounts are due to renew/)).toBeVisible();
});
test('panel preview closes to a clickable artifact card and restores keyboard focus', { tag: '@viewport-matrix' }, async ({ page }, info) => {
  const api = await installArtifacts(page);
  Object.assign(api.types[0], { name: 'report', label: 'Report', description: 'Read and download a standalone Markdown document.' });

  for (const width of viewportWidths([1440, 390])) {
    await page.setViewportSize({ width, height: 844 });
    await openArtifacts(page);
    await select(page, 'Report');
    const drawer = panel(page);
    const stage = drawer.locator('acorn-split-layout.artifact-preview-context');
    const frame = drawer.locator('acorn-panel.artifact-panel-preview');
    const title = frame.getByRole('heading', { name: 'Quarterly renewal review', exact: true });
    const close = frame.getByRole('button', { name: 'Close artifact preview', exact: true });
    const card = stage.locator('acorn-artifact-result-item');
    const open = card.getByRole('button', { name: 'Open Quarterly renewal review', exact: true });

    await expect(title).toBeVisible();
    await expect(frame.getByRole('heading', { name: 'Renewal outlook', exact: true })).toBeVisible();
    await expect(detailsRail(page)).toBeVisible();
    await expect.poll(() => stage.evaluate(element => {
      const style = getComputedStyle(element);
      const takeover = element.shadowRoot?.querySelector('.takeover');
      if (!takeover) return false;
      const probe = document.createElement('span');
      probe.style.color = style.getPropertyValue('--acorn-bg-muted');
      probe.style.backgroundColor = style.getPropertyValue('--acorn-bg-surface');
      document.body.append(probe);
      const colors = getComputedStyle(probe);
      const matches = getComputedStyle(takeover).backgroundColor === colors.color && colors.color !== colors.backgroundColor;
      probe.remove();
      return matches;
    })).toBe(true);
    if (process.env.ARTIFACTS_SHOTS) await drawer.screenshot({ path: info.outputPath(`artifact-panel-open-${width}.png`) });

    await close.click();
    await expect(frame).toHaveCount(0);
    await expect(open).toBeFocused();
    await expect(drawer.getByText('Read and download a standalone Markdown document.', { exact: true })).toBeVisible();
    await expect(detailsRail(page)).toBeVisible();
    if (process.env.ARTIFACTS_SHOTS) await drawer.screenshot({ path: info.outputPath(`artifact-card-closed-${width}.png`) });

    await open.click();
    await expect(title).toBeFocused();
    await title.press('Escape');
    await expect(open).toBeFocused();
    await open.press('Enter');
    await expect(title).toBeFocused();
    await expect(frame.getByRole('heading', { name: 'Renewal outlook', exact: true })).toBeVisible();
    const status = detailsRail(page).getByRole('term').filter({ hasText: 'Status' });
    await status.scrollIntoViewIfNeeded();
    await expect(status).toBeInViewport();
  }
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});

test('local/artifact-type.preview renders a waterfall sample with data', async ({ page }) => {
  const api = await installArtifacts(page);
  Object.assign(api.types[0], { name: 'waterfall_chart', label: 'Waterfall chart' });
  await openArtifacts(page);
  await select(page, 'Waterfall chart');
  const preview = artifactPreview(page);
  const card = preview.locator('acorn-report-card').first();
  const heading = preview.getByRole('heading', { name: 'Quarterly revenue contributions', exact: true });
  await expect(heading).toHaveCount(1);
  await expect(heading).toBeVisible();
  await card.getByRole('tab', { name: 'Table', exact: true }).click();
  await expect(card.getByRole('table')).toContainText('Central');
});
test('local/artifact-type.preview.display-mode',async({page})=>{const api=await installArtifacts(page);api.types[1].example_data={title:'Preview'};await openArtifacts(page);await select(page);await expect(artifactPreview(page)).toHaveAttribute('data-preview-chrome','content',{timeout:2000});await expect(panel(page).getByRole('button',{name:'Close artifact preview',exact:true})).toHaveCount(0);await clickSettledClose(panel(page).getByRole('button',{name:'Close artifact details',exact:true}));api.types[1].display_mode='panel';await select(page);await expect(artifactPreview(page)).toHaveAttribute('data-preview-chrome','panel');});
test('local/artifact-type.preview.a2mdx @requires-shared-renderer',async({page})=>{const api=await installArtifacts(page);Object.assign(api.types[1],{mdx_source:'@surface test catalog=basic\n@root\n<Text id="title">{{ /title }}</Text>',example_data:{'/title':'Rendered shared A2MDX'}});await openArtifacts(page);await select(page);await expect(artifactPreview(page).getByText('Rendered shared A2MDX',{exact:true})).toBeVisible({timeout:2000});});
test('local/artifact-type.preview.invalid @requires-shared-renderer',async({page})=>{const api=await installArtifacts(page);Object.assign(api.types[1],{mdx_source:'invalid source',example_data:{}});await openArtifacts(page);await select(page);await expect(artifactPreview(page).getByRole('alert')).toContainText('A2MDX',{timeout:2000});await expect(typesTable(page)).toBeVisible();});
test('local/artifact-type.preview.actions-inert @requires-shared-renderer',async({page})=>{const api=await installArtifacts(page);Object.assign(api.types[1],{mdx_source:'@surface test catalog=basic\n@root\n<Button id="act" action="open" label="Open example" />',example_data:{}});await openArtifacts(page);await select(page);await expect(artifactPreview(page).getByRole('button',{name:'Open example',exact:true})).toBeDisabled({timeout:2000});expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/artifact-type.detail.close',async({page})=>{await installArtifacts(page);await openArtifacts(page);await artifactSearch(page).fill('Quarterly');await select(page);await expect(panel(page)).toBeVisible({timeout:2000});await clickSettledClose(panel(page).getByRole('button',{name:'Close artifact details',exact:true}));await expect(panel(page)).toHaveCount(0);await expect(artifactSearch(page)).toHaveValue('Quarterly');await expect(typesTable(page).locator('tbody tr')).toHaveCount(1);});

test('artifact editing returns to the preview and saves only changed metadata', async ({ page }, info) => {
  const api = await installArtifacts(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/configuration/agents?provider=demo&scopeType=tenant');
  await page.getByRole('navigation', { name: 'Area pages', exact: true })
    .getByRole('link', { name: 'Artifacts', exact: true }).click();
  await select(page);
  const drawer = panel(page);
  const preview = artifactPreview(page);
  const rail = detailsRail(page);
  await expect(preview).toBeVisible();
  await expect(rail).toBeVisible();
  await expect(drawer.getByText('Summarize renewal risks in Markdown.', { exact: true })).toHaveCount(0);

  const availability = page.locator('#artifact-availability-type-user');
  await expect(availability).toBeEnabled();
  await drawer.getByRole('button', { name: 'Edit artifact', exact: true }).click();
  await expect(availability).toBeDisabled();
  const name = drawer.getByRole('textbox', { name: 'Name', exact: true });
  await expect(name).toBeFocused();
  await expect(preview).toHaveCount(0);
  await expect(rail).toHaveCount(0);
  await name.fill('Renewal brief');
  await drawer.getByRole('combobox', { name: 'Display mode', exact: true }).click();
  await page.getByRole('option', { name: 'Panel', exact: true }).click();
  await expect(drawer.getByRole('button', { name: 'Clear changes', exact: true })).toBeVisible();
  if (process.env.ARTIFACTS_SHOTS) await drawer.screenshot({ path: info.outputPath('artifact-item-editor.png') });
  await drawer.getByRole('button', { name: 'Save artifact', exact: true }).click();
  await expect(drawer.getByRole('heading', { name: 'Renewal brief', exact: true, level: 2 })).toBeFocused();
  await expect(availability).toBeEnabled();
  await expect(preview).toBeVisible();
  await expect(rail.getByRole('definition')).toHaveText(['Available', 'User', 'Panel']);
  expect(api.commands.map(command => command.changes)).toEqual([{ label: 'Renewal brief', display_mode: 'panel' }]);
});

test('artifact item details clears drafts, reconciles a lost save and protects system records', async ({ page }) => {
  const api = await installArtifacts(page);
  await page.goto('/configuration/agents?provider=demo&scopeType=tenant');
  await page.getByRole('navigation', { name: 'Area pages', exact: true })
    .getByRole('link', { name: 'Artifacts', exact: true }).click();
  await select(page);
  const drawer = panel(page);
  const edit = drawer.getByRole('button', { name: 'Edit artifact', exact: true });
  const description = drawer.getByRole('textbox', { name: 'Description', exact: true });
  const preview = artifactPreview(page);
  await edit.click();
  await expect(preview).toBeHidden();
  await drawer.getByRole('button', { name: 'Done editing', exact: true }).click();
  await expect(preview).toBeVisible();

  await edit.click();
  await description.fill('Discard this draft');
  const confirmation = page.getByRole('alertdialog', { name: 'Unsaved artifact changes', exact: true });
  const keepEditing = confirmation.getByRole('button', { name: 'Keep editing', exact: true });
  await clickSettledClose(drawer.getByRole('button', { name: 'Close artifact details', exact: true }));
  await expect(confirmation).toBeVisible();
  await keepEditing.click();
  await expect(description).toHaveValue('Discard this draft');
  await description.press('Escape');
  await expect(confirmation).toBeVisible();
  await keepEditing.click();
  await drawer.getByRole('button', { name: 'Clear changes', exact: true }).click();
  await expect(preview).toBeVisible();
  await expect(drawer).toContainText('Summarize renewal risks.');
  expect(api.commands).toEqual([]);

  await edit.click();
  await description.fill('Summarize the new renewal risks.');
  api.afterWriteError = true;
  await drawer.getByRole('button', { name: 'Save artifact', exact: true }).click();
  await expect(drawer.getByRole('alert')).toContainText('Couldn’t confirm the save');
  await expect(description).toHaveValue('Summarize the new renewal risks.');
  await drawer.getByRole('button', { name: 'Check saved details', exact: true }).click();
  await expect(description).toHaveCount(0);
  await expect(drawer).toContainText('Summarize the new renewal risks.');
  expect(api.commands).toHaveLength(1);
  await clickSettledClose(drawer.getByRole('button', { name: 'Close artifact details', exact: true }));
  await select(page, 'Records table');
  await expect(edit).toHaveCount(0);
});
