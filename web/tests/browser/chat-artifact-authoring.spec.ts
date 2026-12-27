import {expect,test} from '@playwright/test';
const panel=(page:import('@playwright/test').Page)=>page.locator('acorn-panel[label="Artifact draft"]');
const warnings=new WeakMap<import('@playwright/test').Page,string[]>();
test.beforeEach(async({page})=>{const entries:string[]=[];warnings.set(page,entries);page.on('console',message=>{if(message.type()==='warning'&&message.text().startsWith('acorn-'))entries.push(message.text());});await page.goto('/tests/browser/probes/artifact-authoring.html');await expect(page.getByRole('button',{name:'Open artifact draft',exact:true})).toHaveCount(2);await page.getByRole('button',{name:'Open artifact draft',exact:true}).first().click();});
test.afterEach(async({page})=>{expect(warnings.get(page)).toEqual([]);});
test('native Composer seed, shared renderer editor, accepted preview and finalization handoffs',async({page})=>{
 const response=page.locator('acorn-main-agent-turn');await expect(response).toContainText('The artifact draft is ready.');await expect(response).toContainText('Review it before saving.');await expect(response).not.toContainText('artifact-marker');await expect(page.getByRole('button',{name:'Open artifact draft',exact:true})).toHaveCount(2);
 const errors:string[]=[];page.on('pageerror',error=>errors.push(error.message));await expect(panel(page).getByText('Generated title',{exact:true})).toBeVisible();await expect(panel(page).getByRole('table',{name:'table',exact:true})).toContainText('Native table');
 await panel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();const field=panel(page).getByRole('textbox',{name:'Example data',exact:true});await field.fill('{"/title":"Local example"}');await expect(panel(page).getByText('Generated title',{exact:true})).toBeVisible();await panel(page).getByRole('button',{name:'Save',exact:true}).click();await expect(panel(page).getByText('Local example',{exact:true})).toBeVisible();await panel(page).getByRole('button',{name:'Create',exact:true}).click();await expect(panel(page)).toContainText('Created');expect(await page.evaluate(()=>Reflect.get(window,'authoringProbe').calls)).toEqual(['send:seed-intent','read:first','save:first','finalize:first','assign','record','return']);expect(errors).toEqual([]);
});
test('unknown write locks the header and recovers by read without replay',async({page})=>{
 await page.evaluate(()=>Reflect.get(window,'authoringProbe').mode('unknown'));await panel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();await panel(page).getByRole('textbox',{name:'Example data',exact:true}).fill('{"/title":"Recovered draft"}');await panel(page).getByRole('button',{name:'Save',exact:true}).click();await expect(panel(page).getByRole('alert')).toHaveCount(1);
 await expect(panel(page).getByRole('button',{name:'Save',exact:true})).toBeDisabled();const save=await panel(page).getByRole('button',{name:'Save',exact:true}).boundingBox();await page.mouse.click(save!.x+save!.width/2,save!.y+save!.height/2);
 await page.getByRole('button',{name:'New conversation',exact:true}).click();await expect(page.getByRole('alertdialog')).toHaveCount(0);await panel(page).getByRole('button',{name:'Check saved draft',exact:true}).click();await expect(panel(page).getByText('Recovered draft',{exact:true})).toBeVisible();expect((await page.evaluate(()=>Reflect.get(window,'authoringProbe').calls)).filter((value:string)=>value.startsWith('save:'))).toHaveLength(1);
});
test('Keep retains editor focus and Discard selects the exact second occurrence',async({page})=>{
 await panel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();const source=panel(page).getByRole('textbox',{name:'A2MDX source',exact:true});await source.fill('@surface local\n@root\n<Text id="local">Local buffer</Text>');await page.getByRole('button',{name:'Open artifact draft',exact:true}).nth(1).click();await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(source).toHaveValue(/Local buffer/);await expect(page.getByRole('button',{name:'Open artifact draft',exact:true}).nth(1)).toBeFocused();await page.getByRole('button',{name:'Open artifact draft',exact:true}).nth(1).click();await page.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(panel(page).getByText('Second draft',{exact:true})).toBeVisible();await expect(panel(page).getByRole('textbox')).toHaveCount(0);
});
test('narrow draft remains reachable with no page overflow',async({page})=>{await page.setViewportSize({width:390,height:844});await expect(panel(page)).toBeInViewport();await panel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();await expect(panel(page).getByRole('textbox',{name:'A2MDX source',exact:true})).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);});
test('initial hydration failure is visible and Retry reads the same occurrence',async({page})=>{
 await panel(page).getByRole('button',{name:'Close artifact draft',exact:true}).click();await page.evaluate(()=>Reflect.get(window,'authoringProbe').mode('read-error'));await page.getByRole('button',{name:'Open artifact draft',exact:true}).first().click();await expect(panel(page).getByRole('alert')).toContainText('Could not load');await expect(panel(page).getByText('Generated title',{exact:true})).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Create',exact:true})).toHaveCount(0);await page.evaluate(()=>Reflect.get(window,'authoringProbe').mode('success'));await panel(page).getByRole('button',{name:'Retry loading artifact draft',exact:true}).click();await expect(panel(page).getByText('Generated title',{exact:true})).toBeVisible();
});
test('pending selection clears the old body and its late read cannot replace a newer selection',async({page})=>{
 await page.evaluate(()=>Reflect.get(window,'authoringProbe').mode('read-held'));await page.getByRole('button',{name:'Open artifact draft',exact:true}).nth(1).click();await expect(panel(page).getByRole('status').filter({hasText:'Loading artifact draft…'}).locator('acorn-loading-indicator')).toBeVisible();await expect(panel(page).getByText('Generated title',{exact:true})).toHaveCount(0);await page.evaluate(()=>Reflect.get(window,'authoringProbe').mode('success'));await page.getByRole('button',{name:'Open artifact draft',exact:true}).first().click();await expect(panel(page).getByText('Generated title',{exact:true})).toBeVisible();await page.evaluate(()=>Reflect.get(window,'authoringProbe').releaseRead());await expect(panel(page).getByText('Second draft',{exact:true})).toHaveCount(0);
});
test('the public ChatWorkspace focus action reaches the authoring heading',async({page})=>{await panel(page).getByRole('button',{name:'Close artifact draft',exact:true}).click();await page.evaluate(()=>Reflect.get(window,'authoringProbe').focusHeading());await expect(page.locator('#chat-heading')).toBeFocused();});
test('literal editor direction stays LTR inside a narrow RTL enlarged surface',async({page})=>{await page.evaluate(()=>{document.documentElement.dir='rtl';document.documentElement.style.fontSize='125%';});await page.setViewportSize({width:390,height:844});await panel(page).getByRole('button',{name:/^Actions for /}).click();await page.getByRole('menuitem',{name:'Edit source'}).click();for(const name of ['A2MDX source','Example data']){const field=panel(page).getByRole('textbox',{name,exact:true});await expect(field).toHaveCSS('direction','ltr');await expect(field.locator('..')).toHaveCSS('direction','rtl');}expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);});

test('discard requires confirmation and retires only the selected draft',async({page})=>{
 const draft=panel(page);
 const menu=draft.getByRole('button',{name:/^Actions for /});
 const discard=page.getByRole('menuitem',{name:'Discard draft'});
 await menu.click();
 await discard.click();
 const dialog=page.getByRole('alertdialog');
 await dialog.getByRole('button',{name:'Cancel'}).click();
 await expect(draft.getByRole('button',{name:'Create',exact:true})).toBeEnabled();
 await menu.click();
 await discard.click();
 await dialog.getByRole('button',{name:'Discard draft'}).click();
 await expect(draft.getByText('Discarded',{exact:true})).toBeVisible();
 await expect(draft.getByRole('button',{name:'Create',exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:'Open artifact draft',exact:true}).nth(1).click();
 await expect(draft.getByText('Second draft',{exact:true})).toBeVisible();
 await expect(draft.getByRole('button',{name:'Create',exact:true})).toBeEnabled();
});
