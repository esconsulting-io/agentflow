import { expect, test } from '@playwright/test';
import { installMentionSaves } from './mentions-mn04-fixture';
import { editMention, mentionEditor as editor } from './mentions-mn03-fixture';
import { mentionPanel, openMention } from './mentions-mn02-fixture';
import { mentionDeferred, mentionQuery, mentionTable } from './mentions-fixture';
import { clickSettledClose } from './drawer-actions';
const save=(page: Parameters<typeof editor>[0])=>editor(page).getByRole('button',{name:'Save',exact:true});
async function start(page: Parameters<typeof editor>[0]) { const api=await installMentionSaves(page);await page.goto('/configuration/mentions');await editMention(page);return api; }
async function change(page: Parameters<typeof editor>[0],value='Updated priority') { await editor(page).getByLabel('Description',{exact:true}).fill(value);await expect(save(page)).toBeEnabled(); }

test('local/mention.edit.save',async({page})=>{
  const api=await start(page);await mentionQuery(page).fill('prior');await change(page,'  A saved definition  ');await save(page).click();
  await expect(editor(page)).toHaveCount(0);await expect(mentionPanel(page)).toContainText('A saved definition');await expect(mentionPanel(page).getByRole('heading',{name:'Priority',exact:true})).toBeFocused();
  expect(api.writes).toHaveLength(1);const write=api.writes[0]!;expect(write.id).toBe('mt-priority-A');expect(write.key).toBe('priority');expect(write.operationId).toBeTruthy();expect(write.context).toContain('customer-success');expect(write.input.description).toBe('A saved definition');expect(write.input).not.toHaveProperty('key');expect(write.input).not.toHaveProperty('is_enabled');expect(api.details[write.id]!.description).toBe('A saved definition');
  await clickSettledClose(mentionPanel(page).getByRole('button',{name:'Close mention details',exact:true}));await expect(mentionQuery(page)).toHaveValue('prior');await expect(mentionTable(page)).toContainText('A saved definition');
  await page.reload();await openMention(page);await expect(mentionPanel(page)).toContainText('A saved definition');
});
test('local/mention.save.pending',async({page})=>{
  const api=await start(page),held=mentionDeferred();api.state.beforeWrite=()=>held.promise;
  await change(page);await save(page).click();await expect(editor(page).getByRole('status').filter({hasText:'Saving mention'})).toBeVisible();await expect(editor(page).getByLabel('Name (required)',{exact:true})).toBeDisabled();await expect(editor(page).getByLabel('Choice 1 name',{exact:true})).toBeDisabled();await expect(editor(page).getByRole('button',{name:'Clear',exact:true})).toBeDisabled();await expect(save(page)).toBeDisabled();
  await clickSettledClose(editor(page).getByRole('button',{name:'Close mention editor',exact:true}));await expect(editor(page)).toBeVisible();await openMention(page,'Support case');await expect(editor(page).getByLabel('Identifier',{exact:true})).toHaveValue('priority');
  held.resolve();await expect(editor(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'View Support case details',exact:true})).toBeFocused();expect(api.writes).toHaveLength(1);expect(api.writes[0]!.id).toBe('mt-priority-A');
});
test('local/mention.save.error',async({page})=>{
  const api=await start(page);
  for(const status of [422,403,503]) {api.state.rejection=status;await change(page,`Keep ${status}`);await save(page).click();await expect(editor(page).getByRole('alert')).toContainText(`Definition rejected (${status})`);await expect(editor(page).getByLabel('Description',{exact:true})).toHaveValue(`Keep ${status}`);await expect(save(page)).toBeEnabled();expect(api.details['mt-priority-A']!.description).toBe('Saved definition for Priority.');}
});
test('local/mention.save.retry',async({page})=>{
  const api=await start(page);api.state.rejection=422;await change(page,'Retry retained draft');await save(page).click();await expect(editor(page).getByRole('alert')).toContainText('Definition rejected');api.state.rejection=0;await save(page).click();await expect(editor(page)).toHaveCount(0);await expect(mentionPanel(page)).toContainText('Retry retained draft');expect(api.writes).toHaveLength(2);expect(api.writes[1]!.input).toEqual(api.writes[0]!.input);expect(api.writes[1]!.id).toBe(api.writes[0]!.id);expect(api.writes[1]!.operationId).not.toBe(api.writes[0]!.operationId);
});
test('local/mention.save.partial',async({page})=>{
  const api=await start(page);api.state.outcome='partial-rejected';await change(page,'Completed metadata');await save(page).click();await expect(editor(page).getByRole('alert')).toContainText('Definition changes were accepted');await expect(editor(page)).toContainText('Availability could not be confirmed');expect(api.details['mt-priority-A']!.description).toBe('Completed metadata');await expect(save(page)).toBeDisabled();await expect(editor(page).getByRole('button',{name:'Clear',exact:true})).toBeDisabled();await clickSettledClose(editor(page).getByRole('button',{name:'Close mention editor',exact:true}));await expect(editor(page)).toBeVisible();await editor(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(editor(page)).toHaveCount(0);await expect(mentionPanel(page)).toContainText('Completed metadata');expect(api.writes).toHaveLength(1);
});
test('local/mention.save.unconfirmed',async({page})=>{
  const api=await start(page);api.state.outcome='unknown-applied';await change(page,'Maybe accepted');await save(page).click();await expect(editor(page).getByRole('alert')).toContainText('The save outcome is unconfirmed');await expect(editor(page).getByLabel('Description',{exact:true})).toHaveValue('Maybe accepted');await expect(save(page)).toBeDisabled();await expect(editor(page).getByRole('button',{name:'Clear',exact:true})).toBeDisabled();await clickSettledClose(editor(page).getByRole('button',{name:'Close mention editor',exact:true}));await expect(editor(page)).toBeVisible();expect(api.writes).toHaveLength(1);expect(api.details['mt-priority-A']!.description).toBe('Maybe accepted');
});
test('local/mention.save.reconcile',async({page})=>{
  const api=await start(page);api.state.outcome='unknown-unapplied';await change(page,'Not yet applied');await save(page).click();await expect(editor(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();api.state.readFailure=true;await editor(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('Couldn’t check saved state');await expect(save(page)).toBeDisabled();api.state.readFailure=false;await editor(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('No saved change was found');await expect(save(page)).toBeEnabled();await expect(editor(page).getByLabel('Description',{exact:true})).toHaveValue('Not yet applied');api.state.outcome='accepted';await save(page).click();await expect(editor(page)).toHaveCount(0);expect(api.writes).toHaveLength(2);expect(api.writes[0]!.id).toBe(api.writes[1]!.id);
});
test('local/mention.save.readback',async({page})=>{
  const api=await start(page),held=mentionDeferred();api.state.response=raw=>({...raw,description:'Response hint only'});api.state.beforeRead=()=>api.writes.length?held.promise:Promise.resolve();
  await change(page,'Authoritative text');await save(page).click();await expect(editor(page).getByRole('status').filter({hasText:'Checking saved state'})).toBeVisible();await expect(editor(page)).toBeVisible();held.resolve();await expect(editor(page).getByRole('alert')).toContainText('Saved values need review');await expect(editor(page)).toContainText('Authoritative text');await page.setViewportSize({width:390,height:400});const useSaved=editor(page).getByRole('button',{name:'Use saved values',exact:true});await useSaved.scrollIntoViewIfNeeded();await expect(useSaved).toBeInViewport();await useSaved.click();await expect(editor(page)).toHaveCount(0);await expect(mentionPanel(page)).toContainText('Authoritative text');await expect(mentionPanel(page)).not.toContainText('Response hint only');expect(api.state.readCount).toBeGreaterThan(1);
});
test('local/mention.save.availability-isolation',async({page})=>{
  const api=await start(page);api.details['mt-priority-A']!.is_enabled=false;await change(page,'Metadata only');await save(page).click();await expect(editor(page)).toHaveCount(0);expect(api.details['mt-priority-A']!.is_enabled).toBe(false);expect(api.writes).toHaveLength(1);expect(api.writes[0]!.input).not.toHaveProperty('is_enabled');await expect(mentionPanel(page).getByText('Disabled',{exact:true})).toBeVisible();
});
test('local/mention.edit.source-required',async({page})=>{
  const api=await installMentionSaves(page);const raw=api.details['mt-account-A']!;raw.locked=false;api.data.mention_types[1]!.locked=false;
  await page.goto('/configuration/mentions');await openMention(page,'Account');await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toBeDisabled();await mentionPanel(page).getByRole('button',{name:'Reload complete mention details',exact:true}).click();await expect(mentionPanel(page).getByRole('button',{name:'Edit',exact:true})).toBeEnabled();expect(api.calls.filter(c=>c.view==='detail'&&c.id==='mt-account-A').map(c=>c.includeSourceConfig)).toEqual(['false','true']);await mentionPanel(page).getByRole('button',{name:'Edit',exact:true}).click();await expect(editor(page).getByLabel('Identifier',{exact:true})).toHaveValue('account');
});
