import {openSettingsSection} from './settings-sections';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installKnowledgeBases } from './knowledge-bases-fixture';
import { clickSettledClose } from './drawer-actions';
const path='/context/knowledge-bases';
const create=(page:Page)=>page.getByRole('button',{name:'Create Knowledge Base',exact:true});
const panel=(page:Page)=>page.getByRole('dialog',{name:'Create Knowledge Base',exact:true});
const name=(page:Page)=>panel(page).getByRole('textbox',{name:'Name (required)',exact:true});
const input=(page:Page)=>panel(page).getByLabel('Source files',{exact:true});
const picker=(page:Page)=>panel(page).getByRole('button',{name:'Choose files',exact:true});
const source=(page:Page,label:string)=>panel(page).getByRole('group',{name:'Source',exact:true}).getByRole('radio',{name:label,exact:true});
const file=(name='guide.txt',content='Guide text')=>({name,mimeType:'text/plain',buffer:Buffer.from(content)});
const selected=(page:Page)=>panel(page).getByRole('list',{name:'Selected files',exact:true}).getByRole('listitem');
const selectionCount=(page:Page)=>panel(page).getByText(/^\d+ files? selected$/);
async function open(page:Page){await page.goto(path);await expect(page.getByRole('rowheader')).toHaveCount(4);await expect(create(page)).toBeEnabled({timeout:1000});await create(page).click();}
async function choose(page:Page,field:string,label:string){if(field==='Source'){await source(page,label).press('Space');return;}await panel(page).getByRole('combobox',{name:field,exact:true}).click();await page.getByRole('option',{name:label,exact:true}).click();}
const cancel=(page:Page)=>clickSettledClose(panel(page).getByRole('button',{name:'Close knowledge base creation',exact:true}));
const submit=(page:Page)=>panel(page).getByRole('button',{name:'Create knowledge base',exact:true}).click();

test('local/knowledge-base.create.open',async({page})=>{
 await installKnowledgeBases(page);await open(page);await expect(panel(page).getByRole('heading',{name:'Create Knowledge Base',exact:true})).toBeVisible();
 await expect(source(page,'Upload files')).toBeChecked();await expect(picker(page)).toBeVisible();await expect(input(page)).toBeAttached();await expect(input(page)).toBeHidden();await expect(name(page)).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toHaveCount(0);
 await expect(selectionCount(page)).toHaveCount(0);
 await input(page).setInputFiles(file());await expect(name(page)).toHaveValue('');await expect(panel(page).getByRole('textbox',{name:'Description',exact:true})).toHaveValue('');await expect(panel(page).getByRole('combobox',{name:'Visibility',exact:true})).toHaveText('Private');await openSettingsSection(panel(page),'Appearance settings');await expect(panel(page).getByRole('textbox',{name:'Icon',exact:true})).toHaveValue('book');await expect(panel(page).getByRole('textbox',{name:'Icon color',exact:true})).toHaveValue('blue');
});
const discard=(page:Page)=>page.getByRole('alertdialog').getByRole('button',{name:'Discard changes'}).click();
test('local/knowledge-base.create.cancel',async({page})=>{
 const api=await installKnowledgeBases(page);await open(page);
 await cancel(page);
 await expect(create(page)).toBeFocused();
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/knowledge-base.create.close',async({page})=>{
 const api=await installKnowledgeBases(page);await open(page);
 await input(page).setInputFiles(file());await name(page).fill('Local changes');
 await page.keyboard.press('Escape');
 const dialog=page.getByRole('alertdialog',{name:'Discard knowledge base draft?'});
 await dialog.getByRole('button',{name:'Keep editing'}).click();
 await expect(name(page)).toBeFocused();
 await expect(name(page)).toHaveValue('Local changes');
 await expect(selected(page)).toContainText('guide.txt');
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/knowledge-base.create.reopen',async({page})=>{
 await installKnowledgeBases(page);await open(page);
 await input(page).setInputFiles(file());await cancel(page);await discard(page);
 await expect(create(page)).toBeFocused();
 await create(page).click();await expect(picker(page)).toBeVisible();
 await expect(name(page)).toHaveCount(0);await expect(selected(page)).toHaveCount(0);
});
test('local/knowledge-base.create.source-type',async({page})=>{
 await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());await name(page).fill('Retained');
 await source(page,'Upload files').press('ArrowRight');
 await expect(source(page,'Website URL')).toBeChecked();await expect(source(page,'Website URL')).toBeFocused();
 await expect(picker(page)).toHaveCount(0);await expect(panel(page).getByRole('textbox',{name:'Website URL (required)',exact:true})).toBeVisible();
 await expect(name(page)).toHaveValue('Retained');
 await panel(page).getByText('Use documents from your device.',{exact:true}).click();
 await expect(source(page,'Upload files')).toBeChecked();await expect(picker(page)).toBeVisible();
 await expect(selected(page)).toHaveCount(1);await expect(selected(page)).toContainText('guide.txt');
});
test('local/knowledge-base.create.files.choose',async({page})=>{
 const errors:string[]=[];page.on('pageerror',error=>errors.push(error.message));const api=await installKnowledgeBases(page);await open(page);
 const chooser=page.waitForEvent('filechooser');await picker(page).press('Enter');await (await chooser).setFiles([file(),file('notes.md')]);
 await expect(selected(page)).toHaveCount(2);
 const dropped=await page.evaluateHandle(()=>{
  const files=new DataTransfer();files.items.add(new File(['Dropped source'],'extra.txt',{type:'text/plain'}));return files;
 });
 await picker(page).dispatchEvent('drop',{dataTransfer:dropped});
 await expect(selected(page)).toHaveCount(3);await expect(selected(page)).toContainText(['guide.txt','notes.md','extra.txt']);
 await expect(input(page)).toHaveValue('');expect(api.calls.every(c=>c.method==='GET')).toBe(true);expect(errors).toEqual([]);
});
test('local/knowledge-base.create.files.picker-cancel',async({page})=>{await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());await name(page).fill('Retain');await input(page).setInputFiles([]);await expect(selected(page)).toHaveCount(1);await expect(name(page)).toHaveValue('Retain');});
test('local/knowledge-base.create.files.remove',async({page})=>{
 const api=await installKnowledgeBases(page);await open(page);
 await input(page).setInputFiles([file(),file('notes.md')]);
 await expect(panel(page).getByText('2 files selected',{exact:true})).toBeVisible();
 await panel(page).getByRole('button',{name:'Remove guide.txt',exact:true}).click();
 await expect(selected(page)).toHaveCount(1);await expect(selected(page)).toContainText('notes.md');
 await expect(panel(page).getByText('1 file selected',{exact:true})).toBeVisible();
 await panel(page).getByRole('button',{name:'Remove notes.md',exact:true}).press('Enter');
 await expect(selected(page)).toHaveCount(0);
 await expect(picker(page)).toBeFocused();
 await expect(selectionCount(page)).toHaveCount(0);
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/knowledge-base.create.files.required',async({page})=>{const api=await installKnowledgeBases(page);await open(page);await expect(name(page)).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Create knowledge base',exact:true})).toHaveCount(0);await expect(picker(page)).toBeVisible();expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/knowledge-base.create.files.duplicates',async({page})=>{await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());await input(page).setInputFiles(file());await expect(selected(page)).toHaveCount(2);await expect(panel(page).getByRole('button',{name:'Remove guide.txt',exact:true})).toHaveCount(2);await panel(page).getByRole('button',{name:'Remove guide.txt',exact:true}).first().click();await expect(selected(page)).toHaveCount(1);});
test('local/knowledge-base.create.files.validation',async({page})=>{const api=await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());await name(page).fill('Retained draft');await input(page).setInputFiles(file('program.exe'));await expect(panel(page).getByRole('alert')).toContainText('Unsupported file type');await expect(selected(page)).toHaveCount(1);await expect(name(page)).toHaveValue('Retained draft');expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/knowledge-base.create.name',async({page})=>{const api=await installKnowledgeBases(page);await open(page);await choose(page,'Source','Website URL');await name(page).fill('  Raw knowledge name  ');await expect(name(page)).toHaveValue('  Raw knowledge name  ');expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
test('local/knowledge-base.create.name-required',async({page})=>{const api=await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());await name(page).fill('   ');await submit(page);await expect(panel(page).getByText('Name is required',{exact:true})).toBeVisible();await expect(name(page)).toBeFocused();expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
for(const [id,label,value] of [['description','Description','Rich saved description'],['group','Group','Customer success'],['tags','Tags',' one,  two,, three '],['icon','Icon','book-open'],['icon-color','Icon color','purple']] as const){
 test(`local/knowledge-base.create.${id}`,async({page})=>{const api=await installKnowledgeBases(page);await open(page);await choose(page,'Source','Website URL');if(id==='icon'||id==='icon-color')await openSettingsSection(panel(page),'Appearance settings');const field=panel(page).getByRole('textbox',{name:label,exact:true});await field.fill(value);await expect(field).toHaveValue(value);expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
}
test('local/knowledge-base.create.visibility',async({page})=>{
 await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());
 const visibility=panel(page).getByRole('combobox',{name:'Visibility',exact:true});
 await expect(visibility).toHaveText('Private');
 const group=panel(page).getByRole('textbox',{name:'Group',exact:true});
 for(const width of [1440,390]){
  await page.setViewportSize({width,height:900});
  const [inputBox,pickerBox]=await Promise.all([group.boundingBox(),visibility.boundingBox()]);
  expect(pickerBox!.x).toBeCloseTo(inputBox!.x,0);
  expect(pickerBox!.y).toBeGreaterThanOrEqual(inputBox!.y+inputBox!.height);
 }
 await visibility.click();
 await expect(page.getByRole('option')).toHaveText(['Private','Public']);
 await page.getByRole('option',{name:'Public',exact:true}).click();
 await expect(visibility).toHaveText('Public');
});
test('local/knowledge-base.create.visibility-contract',async({page})=>{
 await installKnowledgeBases(page);await open(page);await input(page).setInputFiles(file());
 await choose(page,'Visibility','Public');
 await cancel(page);await discard(page);await create(page).click();await input(page).setInputFiles(file('new.txt'));
 await expect(panel(page).getByRole('combobox',{name:'Visibility',exact:true})).toHaveText('Private');
});
test('local/knowledge-base.list.icon-color',async({page})=>{const api=await installKnowledgeBases(page);Object.assign(api.records[0],{icon:'database',iconColor:'blue'});await page.goto(path);const icon=page.getByRole('button',{name:'Open Alpha handbook',exact:true}).locator('[data-record-icon]');await expect(icon).toHaveAttribute('data-record-icon','database');expect(await icon.evaluate(e=>(e as HTMLElement).style.color)).toContain('--acorn-avatar-palette-light-blue-foreground');});

test('KP03 creation opens a modal drawer and retains the catalog at desktop and phone widths',async({page},info)=>{
 await installKnowledgeBases(page);await page.setViewportSize({width:1600,height:1000});await open(page);
 await expect(panel(page)).toHaveAttribute('aria-modal','true');
 await expect(panel(page).getByRole('heading',{name:'Create Knowledge Base',exact:true})).toBeFocused();
 await expect(page.getByRole('searchbox',{name:'Search knowledge bases',exact:true})).toHaveCount(0);
 await expect(page.locator('acorn-split-layout.agents-workspace-split')).toHaveAttribute('view','primary');
 await input(page).setInputFiles(file());await name(page).fill('Support onboarding');await expect(page.getByText('Alpha handbook',{exact:true})).toBeVisible();
 if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:info.outputPath('create-wide.png')});
 await page.setViewportSize({width:320,height:568});await expect(panel(page)).toBeVisible();await expect(name(page)).toHaveValue('Support onboarding');
 await openSettingsSection(panel(page),'Ingestion and indexing settings');await openSettingsSection(panel(page),'Multi-vector');await panel(page).getByRole('switch',{name:'Enable multi-vector',exact:true}).check();await panel(page).getByRole('spinbutton',{name:'description alpha',exact:true}).scrollIntoViewIfNeeded();await expect(panel(page).getByRole('spinbutton',{name:'description alpha',exact:true})).toBeInViewport();
 await expect(panel(page).getByRole('button',{name:'Close knowledge base creation',exact:true})).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 if(process.env.KB_SCREENSHOT_DIR)await page.screenshot({path:info.outputPath('create-narrow.png')});
 await page.keyboard.press('Escape');await discard(page);await expect(panel(page)).toHaveCount(0);await expect(create(page)).toBeFocused();
});
