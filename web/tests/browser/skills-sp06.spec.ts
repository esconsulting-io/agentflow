import { openSkillFileChooser } from './upload-dialogs';
import { clickSettledClose } from './drawer-actions';
import {expect,test}from'@playwright/test';
import type{Page}from'@playwright/test';
import {installSkillSave}from'../fixtures/skills/sp06';
import {skillPackage}from'../fixtures/skills/sp03';
const saved=(p:Page)=>p.locator('acorn-panel[label="Skill details"]'),editor=(p:Page)=>p.locator('acorn-panel[label="Skill editor"]'),created=(p:Page)=>p.getByRole('dialog',{name:'New skill',exact:true});
async function edit(p:Page){await p.goto('/configuration/skills');await p.getByRole('button',{name:'Open appointment-scheduling',exact:true}).click();await saved(p).getByRole('button',{name:'Edit',exact:true}).click();await expect(editor(p).getByRole('textbox',{name:'Description',exact:true})).toBeVisible();}
async function create(p:Page){await p.goto('/configuration/skills');await p.getByRole('button',{name:'Create',exact:true}).click();const c=await openSkillFileChooser(p);await c.setFiles(skillPackage);await expect(created(p).getByRole('textbox',{name:'Name (required)',exact:true})).toBeVisible();}

test('local/skill.save.validate-files',async({page})=>{
 const api=await installSkillSave(page);api.preview.files={'/bad.txt':'bad'};await create(page);await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(created(page).getByRole('alert')).toContainText('Path must be relative');await expect(created(page)).toBeVisible();expect(api.operations).toEqual([]);
});
test('local/skill.import.save',async({page})=>{
 const api=await installSkillSave(page);await create(page);await created(page).getByRole('textbox',{name:'Name (required)',exact:true}).fill('  appointment-planning  ');await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-planning',exact:true})).toBeVisible();await expect(created(page)).toHaveCount(0);expect(api.operations).toHaveLength(1);expect(api.operations[0]!.body).toEqual({name:'appointment-planning',description:'Plan appointments',body:'# Steps',tags:['scheduling'],files:{'references/guide.md':'# Guide'},required_tools:['schedule_appointment']});expect(api.details.get('skill-C')!.name).toBe('appointment-planning');
});
test('local/skill.content.edit saves edits from both tabs in one write', async ({ page }) => {
  const api = await installSkillSave(page);
  api.details.get('skill-A')!.tags = ['existing, exact', 'scheduling'];
  await edit(page);
  const panel = editor(page);
  const description = panel.getByRole('textbox', { name: 'Description', exact: true });
  const tags = panel.getByRole('textbox', { name: 'Tag name', exact: true });
  const save = panel.getByRole('button', { name: 'Save changes', exact: true });
  await description.fill('');
  await tags.fill('first');
  await expect(save).toBeDisabled();
  await tags.press('Enter');
  await panel.getByRole('button', { name: 'Remove tag scheduling', exact: true }).click();

  await panel.getByRole('tab', { name: /^Files/ }).click();
  await panel.getByRole('textbox', { name: 'Playbook', exact: true }).fill('');
  await expect(save).toHaveCount(1);
  await panel.getByRole('tab', { name: 'Overview', exact: true }).click();
  await expect(description).toHaveValue('');
  await expect(panel.getByRole('button', { name: 'Remove tag first', exact: true })).toBeVisible();
  await panel.getByRole('tab', { name: /^Files/ }).click();
  await expect(panel.getByRole('textbox', { name: 'Playbook', exact: true })).toHaveValue('');
  expect(api.operations).toEqual([]);
  await save.click();
  await expect(panel).toHaveCount(0);
  await saved(page).getByRole('tab', { name: 'Overview', exact: true }).click();
  await expect(saved(page)).toContainText('No description provided.');
  expect(api.operations).toHaveLength(1);
  expect(api.operations[0]!.id).toBe('skill-A');
  expect(api.operations[0]!.body).toEqual({
    description: '', body: '', tags: ['existing, exact', 'first'], required_tools: ['schedule_appointment'],
    files: { 'references/guide.md': '# Guide\nUse schedule', 'scripts/check.py': 'print("ready")\n' },
    delete_files: [], expected_revision: 7,
  });
  expect(api.details.get('skill-A')!.revision).toBe(8);
});
test('local/skill.save.pending',async({page})=>{
 const api=await installSkillSave(page);let release!:()=>void;api.beforeWrite=()=>new Promise<void>(resolve=>{release=resolve;});await edit(page);await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('Pending');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect.poll(()=>api.operations.length).toBe(1);for(const label of['Description','Tag name'])await expect(editor(page).getByRole('textbox',{name:label,exact:true})).toBeDisabled();await editor(page).getByRole('tab',{name:/^Files/}).click();await expect(editor(page).getByRole('textbox',{name:'Playbook',exact:true})).toBeDisabled();await editor(page).getByRole('tab',{name:'Overview',exact:true}).click();await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toBeDisabled();await expect(editor(page).getByRole('button',{name:'Clear changes',exact:true})).toBeDisabled();release();await expect(saved(page)).toContainText('Pending');expect(api.operations).toHaveLength(1);
});
test('local/skill.save.error',async({page})=>{
 const api=await installSkillSave(page);api.rejectWrites=1;await edit(page);await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('Retained');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('Unable to save skill');await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('Retained');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toBeEnabled();expect(api.details.get('skill-A')!.description).toBe('Saved appointment guidance.');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(saved(page)).toContainText('Retained');expect(api.operations).toHaveLength(2);
});
test('local/skill.save.revision-conflict',async({page})=>{
 const api=await installSkillSave(page);await edit(page);Object.assign(api.details.get('skill-A')!,{revision:8,description:'Newer saved work'});await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('Local work');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('changed');await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('Local work');expect(api.operations[0]!.body.expected_revision).toBe(7);expect(api.details.get('skill-A')!.description).toBe('Newer saved work');await editor(page).getByRole('button',{name:'Reload current values',exact:true}).click();await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('Newer saved work');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toHaveCount(0);
});
test('local/skill.save.readback',async({page})=>{
 const api=await installSkillSave(page);api.readbackFailures=1;await create(page);await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(created(page).getByRole('alert')).toContainText('confirm');await expect(created(page).getByRole('button',{name:'Save',exact:true})).toBeDisabled();expect(api.details.has('skill-C')).toBe(true);expect(api.operations).toHaveLength(1);await created(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-planning',exact:true})).toBeVisible();expect(api.operations).toHaveLength(1);
});
test('local/skill.save.scoped-sync',async({page})=>{
 const api=await installSkillSave(page);api.provisionalDescription='Provisional write response';await page.setViewportSize({width:1440,height:1000});await edit(page);const reads=api.reads.length;await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('Durable scoped description');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(saved(page).getByText('Durable scoped description',{exact:true})).toBeVisible();await expect.poll(()=>api.reads.length).toBeGreaterThan(reads);const row=page.getByRole('table',{name:'Skills',exact:true}).getByRole('row').filter({hasText:'appointment-scheduling'});await expect(row).toContainText('Durable scoped description');await expect(row).not.toContainText('Provisional write response');await expect(row).toContainText('Department override');expect(api.operations[0]!.url.searchParams.get('scopeId')).toBe('customer-success');
});
test('SP06 reconciles accepted create with a lost response by original canonical name without a duplicate create',async({page})=>{
 const api=await installSkillSave(page);api.dropCreateResponse=true;await create(page);await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(created(page).getByRole('button',{name:'Check saved state',exact:true})).toBeVisible();await expect(created(page).getByRole('button',{name:'Save',exact:true})).toBeDisabled();expect(api.operations).toHaveLength(1);expect(api.details.has('skill-C')).toBe(true);await created(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-planning',exact:true})).toBeVisible();expect(api.operations).toHaveLength(1);expect(api.lookupReads[0]!.searchParams.get('name')).toBe('appointment-planning');expect(api.lookupReads[0]!.searchParams.get('scopeId')).toBe(api.operations[0]!.url.searchParams.get('scopeId'));
});
test('SP06 completes SP03 required-tools create persistence and SP04 exact raw tags/body persistence',async({page})=>{
 const api=await installSkillSave(page);await create(page);await created(page).getByRole('textbox',{name:'Tags',exact:true}).fill(' first, , first, second ');await created(page).getByRole('textbox',{name:'Playbook',exact:true}).fill('\n"raw" \\body\n');await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(saved(page)).toBeVisible();await expect(saved(page).getByText('schedule_appointment',{exact:true})).toBeVisible();expect(api.operations[0]!.body.required_tools).toEqual(['schedule_appointment']);expect(api.details.get('skill-C')!.required_tools).toEqual(['schedule_appointment']);expect(api.details.get('skill-C')!.tags).toEqual(['first','first','second']);expect(api.details.get('skill-C')!.body).toBe('\n"raw" \\body\n');
});
test('local/skill.files.delete-persist', async ({ page }) => {
  const api = await installSkillSave(page);
  await edit(page);
  const panel = editor(page);
  await panel.getByRole('tab', { name: /^Files/ }).click();
  const actions = panel.getByRole('button', { name: 'More actions for references/guide.md', exact: true });
  const confirm = page.getByRole('alertdialog', { name: 'Remove file?', exact: true });
  await actions.click();
  await page.getByRole('menuitem', { name: 'Remove file', exact: true }).click();
  await confirm.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(actions).toBeFocused();
  await actions.click();
  await page.getByRole('menuitem', { name: 'Remove file', exact: true }).click();
  await confirm.getByRole('button', { name: 'Remove file', exact: true }).click();
  await expect(panel.getByRole('treeitem', { name: 'guide.md', exact: true })).toHaveCount(0);
  await panel.getByRole('treeitem', { name: 'check.py', exact: true }).click();
  await panel.getByRole('textbox', { name: 'File contents', exact: true }).fill('print("changed")\n');
  expect(api.files.has('skill-A:references/guide.md')).toBe(true);
  expect(api.operations).toEqual([]);
  await panel.getByRole('button', { name: 'Save changes', exact: true }).click();
  await expect(panel).toHaveCount(0);
  expect(api.operations[0]!.body.delete_files).toEqual(['references/guide.md']);
  expect(api.files.has('skill-A:references/guide.md')).toBe(false);
  expect(api.details.get('skill-A')!.files.map(file => file.path)).toEqual(['scripts/check.py']);
  await expect(saved(page).getByRole('treeitem', { name: 'guide.md', exact: true })).toHaveCount(0);
  await expect(saved(page)).toContainText('print("changed")');
});

test('local/skill.files stages uploads and blank files before saving', async ({ page }) => {
  const api = await installSkillSave(page);
  await edit(page);
  const panel = editor(page);
  await panel.getByRole('tab', { name: /^Files/ }).click();
  const add = panel.getByRole('button', { name: 'Add file', exact: true });
  await add.click();
  await page.getByRole('menuitem', { name: 'Upload files', exact: true }).click();
  const upload = panel.locator('input[type=file]');
  await upload.setInputFiles({
    name: 'invalid.bin', mimeType: 'application/octet-stream', buffer: Buffer.from([0, 1, 2]),
  });
  await expect(panel.getByRole('alert')).toContainText('binary data');
  await upload.setInputFiles({
    name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('UTF-8 notes: café'),
  });
  await expect(panel.getByRole('textbox', { name: 'File contents', exact: true })).toHaveValue('UTF-8 notes: café');
  await add.click();
  await page.getByRole('menuitem', { name: 'Create blank file', exact: true }).click();
  await panel.getByRole('textbox', { name: 'File path (required)', exact: true }).fill('references/follow-up.md');
  await panel.getByRole('button', { name: 'Create file', exact: true }).click();
  await panel.getByRole('textbox', { name: 'File contents', exact: true }).fill('# Follow up');
  expect(api.operations).toEqual([]);
  await panel.getByRole('button', { name: 'Save changes', exact: true }).click();
  await expect(panel).toHaveCount(0);
  expect(api.operations).toHaveLength(1);
  expect(api.files.get('skill-A:notes.txt')).toBe('UTF-8 notes: café');
  expect(api.files.get('skill-A:references/follow-up.md')).toBe('# Follow up');
});

test('SP06 retains local work when independent readback differs, until deliberate reload',async({page})=>{
 const api=await installSkillSave(page);api.afterStore=async call=>{const current=api.details.get(call.id)!;api.details.set(call.id,{...current,description:'Other saved values',revision:current.revision+1});};await edit(page);await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('My save intent');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('Saved values differ');await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('My save intent');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toBeDisabled();await editor(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('Saved values differ');expect(api.operations).toHaveLength(1);await editor(page).getByRole('button',{name:'Reload current values',exact:true}).click();await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('Other saved values');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toHaveCount(0);expect(api.operations).toHaveLength(1);
});

test('SP06 static demo saves and independently rereads the preview record and file within the workspace',async({page})=>{
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await create(page);await created(page).getByRole('button',{name:'Save',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-planning',exact:true})).toBeVisible();await saved(page).getByRole('tab',{name:/^Files/}).click();await saved(page).getByRole('treeitem',{name:'guide.md',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'Guide',exact:true})).toBeVisible();await clickSettledClose(saved(page).getByRole('button',{name:'Close skill details',exact:true}));await page.getByRole('button',{name:'Open appointment-planning',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-planning',exact:true})).toBeVisible();
});

test('SP06 renders uncertain save recovery with locked fields across wide, narrow and RTL layouts',async({page}, info)=>{
 const api=await installSkillSave(page);api.readbackFailures=1;await page.setViewportSize({width:1440,height:1000});await edit(page);await editor(page).getByRole('textbox',{name:'Description',exact:true}).fill('Saved appointment guidance after review');await editor(page).getByRole('button',{name:'Save changes',exact:true}).click();await expect(editor(page).getByRole('alert')).toContainText('confirm');await expect(editor(page).getByRole('textbox',{name:'Description',exact:true})).toBeDisabled();await expect(editor(page).getByRole('button',{name:'Clear changes',exact:true})).toBeDisabled();await page.screenshot({path:info.outputPath('skills-sp06-wide.png')});
 await page.setViewportSize({width:390,height:844});await editor(page).getByRole('button',{name:'Check saved state',exact:true}).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:info.outputPath('skills-sp06-narrow.png')});
 await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await editor(page).getByRole('tab',{name:/^Files/}).click();
 await editor(page).getByRole('treeitem',{name:'SKILL.md',exact:true}).click();
 await expect(editor(page).getByRole('textbox',{name:'Playbook',exact:true})).toHaveValue('# Appointment playbook\nUse the scheduling tool.');await expect(editor(page).getByRole('textbox',{name:'Playbook',exact:true})).toHaveCSS('direction','ltr');await expect.poll(()=>editor(page).getByRole('textbox',{name:'Playbook',exact:true}).evaluate(el=>el.getBoundingClientRect().height)).toBeGreaterThan(100);await page.screenshot({path:info.outputPath('skills-sp06-rtl.png')});await editor(page).getByRole('button',{name:'Check saved state',exact:true}).click();await expect(saved(page).getByRole('heading',{name:'appointment-scheduling',exact:true})).toBeFocused();await saved(page).getByRole('tab',{name:'Overview',exact:true}).click();await expect(saved(page)).toContainText('Saved appointment guidance after review');expect(api.operations).toHaveLength(1);
});
