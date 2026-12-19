import {test,expect} from '@playwright/test';
import type {BrowserContext,Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
const errors=new WeakMap<Page,string[]>();
test.beforeEach(async({page})=>{const list:string[]=[];errors.set(page,list);page.on('pageerror',e=>list.push(e.message));await page.addInitScript(()=>{window.__personalErrors=[];window.addEventListener('error',e=>window.__personalErrors!.push(e.message));});});
test.afterEach(async({page})=>{expect(errors.get(page)).toEqual([]);if(!page.isClosed())expect(await page.evaluate(()=>window.__personalErrors)).toEqual([]);});
declare global {interface Window {__personalErrors?:string[]}}
function deferred(){let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return{promise,resolve};}
async function setup(context:BrowserContext,page:Page,saved={nickname:'Fictitious Alex',role:'Designer',location:'Toronto',aboutUser:'Use concise examples.'}){
 await connect(context,page);await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible({timeout:15000});
 const wire={saved,patches:[] as unknown[],status:200,reads:0,failNextRead:false,readStatus:200,lose:false,owner:'sdk-user',hold:null as ReturnType<typeof deferred>|null,holdRead:null as ReturnType<typeof deferred>|null};
 await context.route('**/api/agentflow/api/v1/settings',async route=>{
  const request=route.request();
  if(request.method()==='GET'&&new URL(page.url()).pathname==='/context/about-you'){
   wire.reads++;
   const status=wire.failNextRead?503:wire.readStatus;
   wire.failNextRead=false;
   if(status!==200){await route.fulfill({status,json:{error:{code:'fixture-read-error',message:'Unavailable'}}});return;}
   if(wire.holdRead)await wire.holdRead.promise;
  }
  if(request.method()==='PATCH'){
   wire.patches.push(request.postDataJSON());if(wire.hold)await wire.hold.promise;
   if(wire.status!==200){await route.fulfill({status:wire.status,json:{error:{code:'fixture-rejected',message:'Rejected'}}});return;}
   wire.saved={...wire.saved,...request.postDataJSON().settings.personalization};
   if(wire.lose){wire.lose=false;await route.abort('connectionreset');return;}
  }
  await route.fulfill({json:{settings:{personalization:wire.saved},user_id:wire.owner,tenant_name:'sdk-tenant'}}).catch(()=>{});
 });
 await page.getByRole('navigation',{name:'Product areas',exact:true}).getByRole('link',{name:'Agent Context',exact:true}).click();
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'About You',exact:true}).click();
 await expect(page.getByRole('textbox',{name:'Nickname',exact:true})).toHaveValue(saved.nickname);return wire;
}
const nickname=(page:Page)=>page.getByRole('textbox',{name:'Nickname',exact:true});
const saveButton = (page: Page) => page.getByRole('button', { name: 'Save personal context', exact: true });
const clearButton = (page: Page) => page.getByRole('button', { name: 'Clear', exact: true });
const saveBar = (page: Page) => page.locator('.unsaved-changes-page-footer');
const title=(page:Page)=>page.locator('acorn-page-content acorn-heading[size="xl"]').getByRole('heading',{name:'About You',level:1,exact:true});
const areaLink=(page:Page,name:string)=>page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name,exact:true});
test('About You shows one heading and labeled placeholders at desktop and phone widths',async({context,page})=>{
 await page.setViewportSize({width:1280,height:900});
 await setup(context,page,{nickname:'',role:'',location:'',aboutUser:''});
 const form=page.getByRole('form',{name:'About You',exact:true});
 const card=form.locator('acorn-content-section[body-surface="framed"]');
 const fields=card.locator('acorn-configuration-form');
 const nicknameLabel=fields.locator('label').filter({hasText:/^Nickname$/});
 const aboutLabel=fields.locator('label').filter({hasText:/^Additional context$/});
 const about=fields.getByRole('textbox',{name:'Additional context',exact:true});
 await expect(title(page)).toBeVisible();
 await expect(form.getByRole('heading')).toHaveCount(0);
 await expect(card.locator('[data-acorn-settings-card]')).toBeVisible();
 await expect(fields.getByRole('textbox')).toHaveCount(4);
 for (const [name, placeholder] of [
  ['Nickname', 'e.g. Alex'],
  ['Role', 'e.g. Designer'],
  ['Location', 'e.g. Toronto'],
  ['Additional context', 'Share what you work on or how you like to work.'],
 ]) {
  const field = fields.getByRole('textbox', { name, exact: true });
  await expect(field).toHaveValue('');
  await expect(field).toHaveAttribute('placeholder', placeholder);
 }
 const rows=fields.locator('[data-acorn-configuration-fields] > [data-acorn-configuration-field]');
 await expect(rows).toHaveCount(4);
 await expect(rows.nth(1)).toHaveCSS('border-block-start-width','1px');
 await expect(form.locator('acorn-badge')).toHaveCount(0);
 await expect(form.getByRole('status')).toHaveCount(0);
 const top=async(locator:typeof about)=>(await locator.boundingBox())!.y;
 expect(await top(title(page))).toBeLessThan(await top(card));
 expect((await nicknameLabel.boundingBox())!.x).toBeLessThan((await nickname(page).boundingBox())!.x);
 expect(await top(aboutLabel)).toBeLessThan(await top(about));
 const compact=(await nickname(page).boundingBox())!, multiline=(await about.boundingBox())!;
 expect(compact.width).toBeLessThan(multiline.width*0.5);
 expect(compact.x+compact.width).toBeCloseTo(multiline.x+multiline.width,0);
 await page.setViewportSize({width:390,height:844});
 await expect.poll(async()=>await top(nicknameLabel)<await top(nickname(page))).toBe(true);
 expect(await top(aboutLabel)).toBeLessThan(await top(about));
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
});
test('About You uses the same Save and Clear in preview', async ({ page }) => {
 await page.route('**/api/runtime-config', async route => {
  const response = await route.fetch();
  const config = await response.json();
  await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
 });
 await page.goto('/context/about-you');
 await expect(nickname(page)).toHaveValue('Alex');
 await expect(saveBar(page)).toHaveCount(0);
 await nickname(page).fill('Avery');
 await expect(saveBar(page)).toContainText('There are unsaved changes');
 await clearButton(page).click();
 await expect(nickname(page)).toHaveValue('Alex');
 await expect(saveBar(page)).toHaveCount(0);
 await nickname(page).fill('Avery');
 await saveButton(page).click();
 await expect(saveBar(page)).toHaveCount(0);
 await expect(page.getByText(/^Saved(?: for this session)?$/)).toHaveCount(0);
 await areaLink(page, 'Files').click();
 await areaLink(page, 'About You').click();
 await expect(nickname(page)).toHaveValue('Avery');
});

test('About You saves only from its bar and reloads the confirmed values', async ({ context, page }) => {
 const wire = await setup(context, page);
 await expect(saveBar(page)).toHaveCount(0);
 await page.clock.install();
 await nickname(page).fill('Sam');
 await page.getByRole('textbox', { name: 'Role', exact: true }).focus();
 await page.clock.runFor(1200);
 await expect(saveBar(page)).toBeVisible();
 expect(wire.patches).toHaveLength(0);
 await page.screenshot({ path: test.info().outputPath('personal-context-unsaved.png'), fullPage: true });
 await saveButton(page).click();
 await expect(saveBar(page)).toHaveCount(0);
 await expect(nickname(page)).toBeFocused();
 expect(wire.patches).toEqual([{ settings: { personalization: { nickname: 'Sam' } } }]);
 await areaLink(page, 'Files').click();
 await areaLink(page, 'About You').click();
 await expect(nickname(page)).toHaveValue('Sam');
});

test('newer personal edits survive a delayed save and need their own Save action', async ({ context, page }) => {
 const wire = await setup(context, page);
 const hold = deferred();
 wire.hold = hold;
 await nickname(page).fill('Earlier');
 await saveButton(page).click();
 await expect(saveButton(page)).toHaveAttribute('aria-disabled', 'true');
 await expect(clearButton(page)).toHaveAttribute('aria-disabled', 'true');
 await expect.poll(() => wire.patches.length).toBe(1);
 await page.getByRole('textbox', { name: 'Role', exact: true }).fill('Newer role');
 wire.hold = null;
 hold.resolve();
 await expect(saveButton(page)).toBeEnabled();
 expect(wire.saved.nickname).toBe('Earlier');
 expect(wire.saved.role).toBe('Designer');
 expect(wire.patches).toHaveLength(1);
 await saveButton(page).click();
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.saved.role).toBe('Newer role');
 expect(wire.patches).toHaveLength(2);
});

test('lost personal save response blocks navigation and checks readback without replay', async ({ context, page }) => {
 const wire = await setup(context, page);
 wire.lose = true;
 await nickname(page).fill('Accepted remotely');
 await saveButton(page).click();
 const check = page.getByRole('button', { name: 'Check saved state', exact: true });
 await expect(check).toBeVisible();
 await expect(saveButton(page)).toHaveAttribute('aria-disabled', 'true');
 await areaLink(page, 'Files').click();
 await expect(title(page)).toBeVisible();
 expect(wire.patches).toHaveLength(1);
 await page.screenshot({ path: test.info().outputPath('personal-context-uncertain.png'), fullPage: true });
 await check.click();
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.patches).toHaveLength(1);
 await areaLink(page, 'Files').click();
 await expect(page.getByRole('heading', { name: 'Files', exact: true, level: 1 })).toBeVisible();
});

test('personal conflict uses the bar to save edits or reload shared values', async ({ context, page }) => {
 const wire = await setup(context, page);
 wire.saved.nickname = 'Other saved name';
 wire.saved.location = 'Other saved city';
 await nickname(page).fill('My nickname');
 await saveButton(page).click();
 await expect(page.getByRole('heading', { name: 'Current saved context', exact: true })).toBeVisible();
 await expect(page.getByText('Other saved name', { exact: true })).toBeVisible();
 expect(wire.patches).toHaveLength(0);
 await page.screenshot({ path: test.info().outputPath('personal-context-conflict.png'), fullPage: true });
 await saveButton(page).click();
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.saved.location).toBe('Other saved city');
 expect(wire.patches).toEqual([{ settings: { personalization: { nickname: 'My nickname' } } }]);

 wire.saved.nickname = 'Alexandra';
 await nickname(page).fill('Alex');
 await saveButton(page).click();
 await expect(page.getByText('Alexandra', { exact: true })).toBeVisible();
 await clearButton(page).click();
 await expect(nickname(page)).toHaveValue('Alexandra');
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.patches).toHaveLength(1);
});

test('leaving About You prompts before discarding and sends no write', async ({ context, page }) => {
 const wire = await setup(context, page);
 await nickname(page).fill('Unsaved nickname');
 const files = areaLink(page, 'Files');
 await files.click();
 const dialog = page.getByRole('alertdialog', { name: 'Discard unsaved changes?' });
 await expect(dialog).toBeVisible();
 expect(wire.patches).toHaveLength(0);
 await dialog.getByRole('button', { name: 'Keep editing' }).click();
 await expect(files).toBeFocused();
 await expect(nickname(page)).toHaveValue('Unsaved nickname');
 await files.click();
 await dialog.getByRole('button', { name: 'Discard changes' }).click();
 await expect(page.getByRole('heading', { name: 'Files', exact: true, level: 1 })).toBeVisible();
 await areaLink(page, 'About You').click();
 await expect(nickname(page)).toHaveValue('Fictitious Alex');
 expect(wire.patches).toHaveLength(0);
});

test('a rejected explicit save keeps the draft and retries through the bar', async ({ context, page }) => {
 const wire = await setup(context, page);
 wire.status = 400;
 await nickname(page).fill('Unsaved nickname');
 await saveButton(page).click();
 await expect(page.getByRole('alert')).toContainText('Your changes weren’t saved');
 await expect(nickname(page)).toHaveValue('Unsaved nickname');
 expect(wire.patches).toHaveLength(1);
 wire.status = 200;
 await saveButton(page).click();
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.saved.nickname).toBe('Unsaved nickname');
 expect(wire.patches).toHaveLength(2);
});

test('reverting a draft during a rejected save clears the bar and error', async ({ context, page }) => {
 const wire = await setup(context, page);
 const hold = deferred();
 const original = wire.saved.nickname;
 wire.hold = hold;
 wire.status = 400;
 await nickname(page).fill('New name');
 await saveButton(page).click();
 await expect.poll(() => wire.patches.length).toBe(1);
 try {
  await nickname(page).fill(original);
 } finally {
  hold.resolve();
 }

 await expect(saveBar(page)).toHaveCount(0);
 await expect(page.getByRole('form', { name: 'About You' }).getByRole('alert')).toHaveCount(0);
 expect(wire.saved.nickname).toBe(original);
 expect(wire.patches).toHaveLength(1);
});

test('changed personal owner cannot dispatch a save or substitute preview values', async ({ context, page }) => {
 const wire = await setup(context, page);
 wire.owner = 'other-user';
 await nickname(page).fill('Do not dispatch');
 await saveButton(page).click();
 await expect(page.getByRole('alert')).toContainText('Personal context is unavailable.');
 await expect(nickname(page)).toHaveCount(0);
 await expect(saveBar(page)).toHaveCount(0);
 expect(wire.patches).toHaveLength(0);
});

test('personal unconfirmed save permits explicit sign-out without mutation replay', async ({ context, page }) => {
 const wire = await setup(context, page);
 await context.route('https://login.example.invalid/v2/logout**', route => route.fulfill({
  contentType: 'text/html', body: 'Signed out of synthetic identity provider',
 }));
 wire.lose = true;
 await nickname(page).fill('Unconfirmed nickname');
 await saveButton(page).click();
 await expect(page.getByRole('button', { name: 'Check saved state', exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Expand navigation', exact: true }).click();
 const signOut = page.getByRole('button', { name: 'Sign out', exact: true });
 await signOut.click();
 const dialog = page.getByRole('alertdialog', { name: 'Sign out', exact: true });
 await expect(dialog).toContainText('A save you already started may still finish.');
 await dialog.getByRole('button', { name: 'Stay signed in', exact: true }).click();
 await expect(nickname(page)).toHaveValue('Unconfirmed nickname');
 expect(wire.patches).toHaveLength(1);
 await signOut.click();
 await dialog.getByRole('button', { name: 'Sign out', exact: true }).click();
 await expect(page).toHaveURL(/login\.example\.invalid\/v2\/logout/);
 expect(wire.patches).toHaveLength(1);
});
test('failed personal reads remain explicit and recover without demo fallback',async({context,page})=>{
 const wire=await setup(context,page),previousReads=wire.reads;
 await areaLink(page,'Files').click();wire.readStatus=503;await areaLink(page,'About You').click();await expect(page.getByRole('button',{name:'Retry loading',exact:true})).toBeVisible();await expect(title(page)).toBeVisible();await expect(nickname(page)).toHaveCount(0);expect(wire.reads).toBe(previousReads+2);
 wire.readStatus=200;await page.getByRole('button',{name:'Retry loading',exact:true}).click();await expect(nickname(page)).toHaveValue('Fictitious Alex');expect(wire.reads).toBe(previousReads+3);expect(wire.patches).toHaveLength(0);
});
test('a transient About You load failure recovers automatically',async({context,page})=>{
 const wire=await setup(context,page),previousReads=wire.reads;
 await areaLink(page,'Files').click();
 const hold=deferred();wire.failNextRead=true;wire.holdRead=hold;
 try {
  await areaLink(page,'About You').click();
  await expect(page.getByText('Loading your personal context…',{exact:true})).toBeVisible();
  await expect(title(page)).toBeVisible();
 } finally { hold.resolve();wire.holdRead=null; }
 await expect(nickname(page)).toHaveValue('Fictitious Alex');
 await expect(page.getByRole('button',{name:'Retry loading',exact:true})).toHaveCount(0);
 expect(wire.reads).toBe(previousReads+2);expect(wire.patches).toHaveLength(0);
});
test('personal context fits narrow RTL with keyboard fields and no body overflow',async({context,page})=>{
 await setup(context,page);await page.setViewportSize({width:390,height:680});await page.evaluate(()=>document.documentElement.dir='rtl');
 await nickname(page).fill('فريق التصميم — Fictitious long nickname '.repeat(4));await expect(saveBar(page)).toBeInViewport();await nickname(page).focus();await page.keyboard.press('Tab');await expect(page.getByRole('textbox',{name:'Role',exact:true})).toBeFocused();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);await page.screenshot({path:test.info().outputPath('personal-context-narrow-rtl.png'),fullPage:true});
});
