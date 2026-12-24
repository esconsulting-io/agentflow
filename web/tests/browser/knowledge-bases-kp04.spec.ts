import {expect,test}from'@playwright/test';
import type{Page}from'@playwright/test';
import{installKnowledgeBases}from'./knowledge-bases-fixture';
import{openSettingsSection}from'./settings-sections';
const panel=(page:Page)=>page.getByRole('dialog',{name:'Create Knowledge Base',exact:true});
async function source(page:Page,label:string){await panel(page).getByRole('radio',{name:label,exact:true}).press('Space');}
async function open(page:Page){const api=await installKnowledgeBases(page);await page.goto('/context/knowledge-bases');await page.getByRole('button',{name:'Create Knowledge Base',exact:true}).click();await source(page,'Website URL');await expect(panel(page).getByRole('textbox',{name:'Website URL (required)',exact:true})).toBeVisible({timeout:1000});await panel(page).getByRole('textbox',{name:'Name (required)',exact:true}).fill('Website knowledge');return api;}
test('local/knowledge-base.create.website.url',async({page})=>{const api=await open(page);const url=panel(page).getByRole('textbox',{name:'Website URL (required)',exact:true});for(const[value,error]of[['','Website URL is required'],['ftp://example.com','Enter a valid HTTP or HTTPS URL'],['nonsense','Enter a valid HTTP or HTTPS URL']]){await url.fill(value);await panel(page).getByRole('button',{name:'Create knowledge base',exact:true}).click();await expect(panel(page).getByText(error,{exact:true})).toBeVisible();}await url.fill('example.com/docs');await source(page,'Upload files');await source(page,'Website URL');await expect(url).toHaveValue('example.com/docs');expect(api.calls.every(c=>c.method==='GET')).toBe(true);});
for(const[id,label,value]of[['depth','Maximum depth','5'],['pages','Maximum pages','40'],['delay','Delay (seconds)','2.5']]as const){test(`local/knowledge-base.create.website.${id}`,async({page})=>{await open(page);await openSettingsSection(panel(page),'Crawl settings');const field=panel(page).getByRole('spinbutton',{name:label,exact:true});await field.fill(value);await source(page,'Upload files');await source(page,'Website URL');await expect(field).toHaveValue(value);await field.fill('');await source(page,'Upload files');await source(page,'Website URL');await expect(field).toHaveValue('');});}
for(const[id,label]of[['include','Include URL patterns'],['exclude','Exclude URL patterns']]as const){test(`local/knowledge-base.create.website.${id}`,async({page})=>{await open(page);await openSettingsSection(panel(page),'Crawl settings');const field=panel(page).getByRole('textbox',{name:label,exact:true}),value=' docs/*,\n guides/*, , ';await field.fill(value);await source(page,'Upload files');await source(page,'Website URL');await expect(field).toHaveValue(value);});}
test('local/knowledge-base.create.website.bounds',async({page})=>{
 const api=await open(page);
 const settings=panel(page).locator('acorn-disclosure[label="Crawl settings"]');
 await expect(settings).toHaveJSProperty('open',false);
 await expect(settings).toContainText('Up to 20 pages');
 await panel(page).getByRole('textbox',{name:'Website URL (required)',exact:true}).fill('https://example.com');
 for(const[label,value,message]of[['Maximum depth','11','Maximum depth must be an integer between 1 and 10'],['Maximum pages','101','Maximum pages must be an integer between 1 and 100'],['Delay (seconds)','0.1','Delay must be between 0.5 and 10 seconds in steps of 0.5']]){
  await openSettingsSection(panel(page),'Crawl settings');
  const field=panel(page).getByRole('spinbutton',{name:label,exact:true}),before=await field.inputValue();
  await field.fill(value);
  await settings.locator('summary').filter({visible:true}).click();
  await expect(settings).toHaveJSProperty('open',false);
  await panel(page).getByRole('button',{name:'Create knowledge base',exact:true}).click();
  await expect(panel(page).getByText(message,{exact:true})).toBeVisible();
  await expect(field).toBeFocused();
  await field.fill(before);
 }
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
