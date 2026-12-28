import { expect,test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillBundle } from '../fixtures/skills/sp05';
const editor=(page:Page)=>page.locator('acorn-panel[label="Skill editor"]');
const bundle = (page: Page) => editor(page).getByRole('tabpanel', { name: /^Files/ });
const contents = (page: Page) => bundle(page).getByRole('textbox', { name: 'File contents', exact: true });
const tree = (page: Page) => bundle(page).getByRole('tree', { name: 'Skill files', exact: true });
const dialog = (page: Page) => page.getByRole('alertdialog', { name: 'Remove file?', exact: true });
async function open(page: Page, empty = false) {
  const api = await installSkillBundle(page, empty);
  await page.goto('/configuration/skills');
  await page.getByRole('button', { name: 'Open appointment-scheduling', exact: true }).click();
  await page.locator('acorn-panel[label="Skill details"]').getByRole('button', { name: 'Edit', exact: true }).click();
  await editor(page).getByRole('tab', { name: /^Files/ }).click();
  if (!empty) await tree(page).getByRole('treeitem', { name: 'guide.md', exact: true }).click();
  return api;
}
async function add(page: Page) {
  await bundle(page).getByRole('button', { name: 'Add file', exact: true }).click();
  await page.getByRole('menuitem', { name: 'Create blank file', exact: true }).click();
  return bundle(page).getByRole('textbox', { name: 'File path (required)', exact: true });
}
async function remove(page: Page, path = 'references/guide.md') {
  const trigger = bundle(page).getByRole('button', { name: `More actions for ${path}`, exact: true });
  await trigger.click();
  await page.getByRole('menuitem', { name: 'Remove file', exact: true }).click();
  return trigger;
}

test('local/skill.files.select',async({page})=>{
 const api=await open(page);await expect(contents(page)).toHaveValue('# Guide\nUse schedule');await bundle(page).getByRole('treeitem',{name:'check.py',exact:true}).click();await expect(contents(page)).toHaveValue('print("ready")\n');await bundle(page).getByRole('treeitem',{name:'guide.md',exact:true}).click();await expect(contents(page)).toHaveValue('# Guide\nUse schedule');expect(api.creates).toEqual([]);
});
test('local/skill.files.content',async({page})=>{
 const api=await open(page);const raw='\n"quotes" and \\slashes\n',files=tree(page),folder=files.getByRole('treeitem',{name:'references',exact:true});await files.focus();await page.keyboard.press('Home');await page.keyboard.press('ArrowDown');await expect(folder).toBeFocused();await page.keyboard.press('ArrowLeft');await expect(folder).toHaveAttribute('aria-expanded','false');await expect(folder).toBeFocused();await contents(page).fill(raw);await contents(page).pressSequentially('tail');await expect(contents(page)).toBeFocused();await expect(folder).toHaveAttribute('aria-expanded','false');await bundle(page).getByRole('treeitem',{name:'check.py',exact:true}).click();await folder.click();await bundle(page).getByRole('treeitem',{name:'guide.md',exact:true}).click();await expect(contents(page)).toHaveValue(raw+'tail');expect(api.files.get('skill-A:references/guide.md')).toBe('# Guide\nUse schedule');expect(api.creates).toEqual([]);
});

test('skill file actions share the row hover and keyboard focus background', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page);
  const script = tree(page).getByRole('treeitem', { name: 'check.py', exact: true });
  const actions = script.getByRole('button', { name: 'More actions for scripts/check.py', exact: true });
  const restingFill = await script.evaluate(row => getComputedStyle(row).backgroundColor);
  await actions.hover();
  await expect(script).not.toHaveCSS('background-color', restingFill);
  await page.mouse.move(0, 0);
  await expect(script).toHaveCSS('background-color', restingFill);

  await tree(page).focus();
  await page.keyboard.press('End');
  await expect(script).toBeFocused();
  await expect(script).not.toHaveCSS('background-color', restingFill);
  await page.keyboard.press('Tab');
  await expect(actions).toBeFocused();
  await expect(script).not.toHaveCSS('background-color', restingFill);
});
test('local/skill.files.add-open',async({page})=>{
 const api=await open(page,true);await expect(tree(page).getByRole('treeitem')).toHaveCount(1);const path=await add(page);await expect(path).toBeFocused();await expect(bundle(page).getByRole('button',{name:'Create file',exact:true})).toBeVisible();await expect(bundle(page).getByRole('button',{name:'Cancel',exact:true})).toBeVisible();expect(api.creates).toEqual([]);
});
test('local/skill.files.add',async({page})=>{
 const api=await open(page);const path=await add(page);await path.fill(' references/new.txt ');await bundle(page).getByRole('button',{name:'Create file',exact:true}).click();await expect(path).toHaveCount(0);await expect(contents(page)).toHaveValue('');await expect(editor(page).getByRole('button',{name:'Save changes',exact:true})).toBeVisible();expect(api.details.get('skill-A')!.files).toHaveLength(2);expect(api.creates).toEqual([]);
});
for(const [id,path,message]of[
 ['empty','   ','Enter a file path.'],
 ['absolute','/private.txt','Path must be relative'],
 ['traversal','references/../private.txt','Path may not contain a “..” segment.'],
 ['backslash','references\\guide.md','Use forward slashes'],
 ['duplicate',' references/guide.md ','A file already exists at this path.'],
]as const)test(`local/skill.files.path-${id}`,async({page})=>{
 const api=await open(page);const field=await add(page);await field.fill(path);await bundle(page).getByRole('button',{name:'Create file',exact:true}).click();await expect(bundle(page).getByText(message,{exact:false})).toBeVisible();await expect(field).toHaveAttribute('aria-invalid','true');await expect(field).toBeFocused();expect(api.creates).toEqual([]);
});
test('local/skill.files.add-cancel',async({page})=>{
 const api=await open(page);let path=await add(page);await path.fill('/bad.txt');await bundle(page).getByRole('button',{name:'Create file',exact:true}).click();await expect(path).toHaveAttribute('aria-invalid','true');await path.fill('valid.txt');await expect(path).not.toHaveAttribute('aria-invalid','true');await expect(bundle(page).getByText('Path must be relative',{exact:false})).toHaveCount(0);await bundle(page).getByRole('button',{name:'Cancel',exact:true}).click();await expect(path).toHaveCount(0);path=await add(page);await expect(path).toHaveValue('');await expect(path).not.toHaveAttribute('aria-invalid','true');expect(api.creates).toEqual([]);
});
test('local/skill.files.remove-open',async({page})=>{
 const api=await open(page);await remove(page);await expect(dialog(page)).toContainText('references/guide.md');expect(api.details.get('skill-A')!.files).toHaveLength(2);expect(api.creates).toEqual([]);
});
test('local/skill.files.remove-cancel',async({page})=>{
 const api=await open(page);const trigger=await remove(page);await dialog(page).getByRole('button',{name:'Cancel',exact:true}).click();await expect(dialog(page)).toHaveCount(0);await expect(trigger).toBeFocused();await expect(contents(page)).toHaveValue('# Guide\nUse schedule');expect(api.creates).toEqual([]);
});
test('local/skill.files.remove',async({page})=>{
 const api=await open(page);await remove(page);await dialog(page).getByRole('button',{name:'Remove file',exact:true}).click();await expect(dialog(page)).toHaveCount(0);await expect(bundle(page).getByRole('textbox',{name:'Playbook',exact:true})).toBeVisible();await expect(bundle(page).getByRole('treeitem',{name:'guide.md',exact:true})).toHaveCount(0);expect(api.details.get('skill-A')!.files).toHaveLength(2);
 await remove(page, 'scripts/check.py');await dialog(page).getByRole('button',{name:'Remove file',exact:true}).click();await expect(tree(page).getByRole('treeitem')).toHaveCount(1);await expect(bundle(page).getByRole('heading',{name:'SKILL.md',exact:true})).toBeFocused();expect(api.creates).toEqual([]);
});

test('SP05 renders native file controls and confirmation across wide, narrow, RTL and keyboard use',async({page}, info)=>{
 await page.setViewportSize({width:1440,height:1000});const api=await open(page);await contents(page).fill('Long local file guidance.\n'+ 'Appointment details '.repeat(40));await expect(page.locator('[data-split-panel-motion]')).toHaveCount(0);await page.screenshot({path:info.outputPath('skills-sp05-wide.png')});
 await page.setViewportSize({width:390,height:844});await contents(page).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:info.outputPath('skills-sp05-narrow.png')});
 await bundle(page).getByRole('button',{name:'Back to files',exact:true}).click();
 const trigger=await remove(page);await expect(dialog(page).getByRole('button',{name:'Cancel',exact:true})).toBeFocused();const bounds=await dialog(page).boundingBox();expect(bounds).not.toBeNull();expect(bounds!.width).toBeLessThanOrEqual(390);await page.screenshot({path:info.outputPath('skills-sp05-confirmation.png')});await page.keyboard.press('Escape');await expect(dialog(page)).toHaveCount(0);await expect(trigger).toBeFocused();
 await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await remove(page);await expect(dialog(page).getByRole('button',{name:'Cancel',exact:true})).toBeFocused();await page.screenshot({path:info.outputPath('skills-sp05-rtl.png')});await page.keyboard.press('Tab');await expect(dialog(page).getByRole('button',{name:'Remove file',exact:true})).toBeFocused();await page.keyboard.press('Enter');await expect(dialog(page)).toHaveCount(0);await expect(bundle(page).getByRole('textbox',{name:'Playbook',exact:true})).toBeVisible();expect(api.details.get('skill-A')!.files).toHaveLength(2);expect(api.creates).toEqual([]);
});
