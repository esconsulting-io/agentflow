import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {dismissNativeReload} from './native-reload';
import {connect} from './sdk-workspace-fixture';
import {brandProfileWire,emptyBrandProfileWire} from '../fixtures/brand-profile';
function gate(){let release!:()=>void,enter!:()=>void;return{waiting:new Promise<void>(r=>release=r),entered:new Promise<void>(r=>enter=r),release:()=>release(),enter:()=>enter()};}
function fixture(){return{media:[] as string[],profile:brandProfileWire() as Record<string,unknown>,assets:{website_url:'https://example.org' as string|null,favicon_url:null,logo_url:'https://example.org/logo.svg',icon_url:null},owner:'sdk-user',status:200,readStatus:200,assetsReadStatus:200,lost:null as string|null,hold:null as ReturnType<typeof gate>|null,revision:123456,calls:[] as {method:string;path:string;body:Record<string,unknown>;headers:Headers}[]};}
const errors=new WeakMap<Page,string[]>();
test.beforeEach(async({page})=>{const seen:string[]=[];errors.set(page,seen);page.on('pageerror',e=>seen.push(e.message));page.on('console',m=>{if(m.type()==='warning')seen.push(m.text());});page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/demo/'))seen.push('Unexpected demonstration request');});await page.addInitScript(()=>{Object.assign(window,{profileBrowserErrors:[]});window.addEventListener('error',e=>(window as any).profileBrowserErrors.push(e.message));});});
test.afterEach(async({page})=>{expect(errors.get(page)).toEqual([]);expect(await page.evaluate(()=>(window as any).profileBrowserErrors??[])).toEqual([]);});
async function setup(context:BrowserContext,page:Page,prepare?:(wire:ReturnType<typeof fixture>)=>void,waitForProfile=true){
 const wire=fixture();prepare?.(wire);
 await connect(context,page,undefined,api=>{const fallback=api.fetcher;api.fetcher=async(input,init)=>{const path=new URL(String(input)).pathname,method=init?.method??'GET',body=init?.body?JSON.parse(String(init.body)):{};
  if(path.endsWith('/brand-media') && method==='GET')return Response.json(wire.media);
  if(method==='DELETE' && path.includes('/brand-media/')){
   const name=path.split('/brand-media/')[1]!;
   wire.media=wire.media.filter(value=>value!==name);
   return new Response(null,{status:204});
  }
  if(path.endsWith('/settings'))return Response.json({settings:{personalization:{nickname:'',role:'',location:'',about_user:''}},user_id:wire.owner,tenant_name:'sdk-tenant'});
  if(!path.includes('/brand-profile')&&!path.endsWith('/brand-assets'))return fallback(input,init);
  wire.calls.push({path,method,body,headers:new Headers(init?.headers)});
  if(method==='GET') {
   const isAssets = path.endsWith('/brand-assets');
   const status = isAssets ? wire.assetsReadStatus : wire.readStatus;
   return Response.json(status === 200 ? (isAssets ? wire.assets : wire.profile) : {detail:'Fixture Brand read failure'}, {status});
  }
  if(wire.status!==200)return Response.json({detail:'Fixture write rejected'},{status:wire.status});
  if(wire.hold){wire.hold.enter();await wire.hold.waiting;}
  if(path.endsWith('/brand-assets'))Object.assign(wire.assets,body);else if(path.endsWith('/reset'))wire.profile=structuredClone(emptyBrandProfileWire);else if(path.endsWith('/regenerate'))wire.profile={...wire.profile,company_name:'Generated fixture company',overview:'Generated fixture overview'};else Object.assign(wire.profile,body);
  if(!path.endsWith('/brand-assets'))wire.profile.updated_at=`2026-11-19T15:00:00.${String(++wire.revision).padStart(6,'0')}`;
  if(wire.lost===path.split('/').at(-1))api.lostResponses.add(`${method} /api/v1/${path.slice(path.indexOf('/api/v1/')+8)}`);
  return Response.json(path.endsWith('/brand-assets')?wire.assets:wire.profile);
 };},'/context/brand');if(waitForProfile)await expect(profile(page).getByRole('textbox',{name:'Company name',exact:true})).toHaveValue('Fictitious Company',{timeout:15000});return wire;
}
const profile=(page:Page)=>page.getByRole('region',{name:'Brand profile',exact:true}),assets=(page:Page)=>page.getByRole('region',{name:'Brand assets',exact:true});
const input=(page:Page,name:string)=>profile(page).getByRole('textbox',{name,exact:true}),save=(page:Page)=>profile(page).getByRole('button',{name:'Save profile',exact:true});
const replacementTrigger=(page:Page)=>profile(page).getByRole('button',{name:'Replace profile',exact:true});
const replacementMenu=(page:Page)=>profile(page).getByRole('menu',{name:'Replace profile',exact:true});
const regenerateDialog=(page:Page)=>page.getByRole('alertdialog',{name:'Regenerate brand profile',exact:true});
async function chooseReplacement(page:Page,name:'Regenerate from website'|'Reset to defaults'){
 await replacementTrigger(page).click();
 await replacementMenu(page).getByRole('menuitem',{name,exact:true}).click();
}
const profileRow=(page:Page,name='Colors 1')=>profile(page).getByRole('group',{name,exact:true});
const colorPicker=(page:Page,row:string)=>profileRow(page,row).locator('acorn-popover');
async function chooseColor(page:Page,label:string,value:string){
 const picker=colorPicker(page,label);
 await picker.getByRole('button',{name:/^Color #/}).click();
 await expect(picker.getByRole('slider',{name:'Hue'})).toBeVisible();
 await picker.getByRole('textbox',{name:'Hex color',exact:true}).fill(value);
 await picker.getByRole('button',{name:'Use color',exact:true}).click();
 await expect(picker.getByRole('button',{name:'Color '+value,exact:true})).toBeVisible();
}
const writes=(wire:ReturnType<typeof fixture>)=>wire.calls.filter(c=>c.method!=='GET');
test('Brand successful regeneration keeps old values until acknowledgment, blocks overlapping writes and preserves the asset draft',async({context,page})=>{
 const held=gate(),wire=await setup(context,page,w=>w.hold=held);await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/kept.svg');await input(page,'Overview').fill('Local profile before regeneration');await chooseReplacement(page,'Regenerate from website');await regenerateDialog(page).getByRole('button',{name:'Replace profile',exact:true}).click();await held.entered;
 try {
  await expect(profile(page).getByRole('status').filter({hasText:'Regenerating profile…'})).toBeVisible();
  await expect(input(page,'Company name')).toHaveValue('Fictitious Company');
  await expect(assets(page).getByRole('button',{name:'Save assets',exact:true})).toBeDisabled();
  const trigger=replacementTrigger(page);
  await expect(trigger).toBeDisabled();
  await trigger.focus();
  await expect(trigger).toHaveAccessibleDescription('Wait for the current profile operation to finish.');
  await trigger.press('Enter');
  await expect(replacementMenu(page)).toBeHidden();
  await page.getByRole('link',{name:'Wiki',exact:true}).click();
  await expect(page).toHaveURL(/\/context\/brand/);
 } finally { held.release();wire.hold=null; }
 await expect(profile(page).getByRole('status').filter({hasText:'Brand profile regenerated and saved.'})).toBeVisible();await expect(input(page,'Company name')).toHaveValue('Generated fixture company');await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/kept.svg');await expect(assets(page).getByRole('button',{name:'Save assets',exact:true})).toBeEnabled();expect(writes(wire)).toHaveLength(1);
});
test('Brand profile rejection retains an explicit retry and server permission denial blocks both forms without clearing drafts',async({context,page})=>{
 const wire=await setup(context,page);wire.status=422;await input(page,'Overview').fill('Retained retry draft');await save(page).click();const retry=profile(page).getByRole('button',{name:'Retry saving profile',exact:true});await expect(retry).toBeVisible();await expect(input(page,'Overview')).toHaveValue('Retained retry draft');wire.status=200;await retry.click();await expect(profile(page).getByRole('status').filter({hasText:'Brand profile saved.'})).toBeVisible();wire.status=403;await input(page,'Overview').fill('Denied draft');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/retained.svg');await save(page).click();await expect(profile(page).getByRole('alert').filter({hasText:'Brand changes require'})).toBeVisible();await expect(input(page,'Overview')).toHaveValue('Denied draft');await expect(input(page,'Overview')).toBeDisabled();await expect(assets(page).getByRole('button',{name:'Save assets',exact:true})).toBeDisabled();expect(writes(wire)).toHaveLength(3);
});
test('Brand lost profile Save confirms with reads without replay and profile-only reload cancellation retains its draft',async({context,page})=>{
 const wire=await setup(context,page,w=>w.lost='brand-profile');await input(page,'Overview').fill('Applied once');await save(page).click();await profile(page).getByRole('button',{name:'Check saved profile',exact:true}).click();await expect(profile(page).getByRole('status').filter({hasText:'Saved profile confirmed.'})).toBeVisible();expect(writes(wire)).toHaveLength(1);await input(page,'Overview').fill('Profile-only reload draft');await dismissNativeReload(page);await expect(input(page,'Overview')).toHaveValue('Profile-only reload draft');
});
test('Brand profile read failure leaves the independently loaded asset form usable and retries the actual profile read',async({context,page})=>{
 const wire=await setup(context,page,w=>w.readStatus=503,false);const retry=profile(page).getByRole('button',{name:'Retry loading brand profile',exact:true});await expect(retry).toBeVisible();await expect(assets(page).getByRole('textbox',{name:'Website URL',exact:true})).toHaveValue('https://example.org');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/read-failure-draft.svg');await expect(assets(page).getByRole('button',{name:'Save assets',exact:true})).toBeEnabled();wire.readStatus=200;await retry.click();await expect(input(page,'Company name')).toHaveValue('Fictitious Company');await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/read-failure-draft.svg');expect(writes(wire)).toHaveLength(0);
});
test('Brand regeneration uses a verified saved website and does not activate from an unsaved asset URL',async({context,page})=>{
 const wire=await setup(context,page,w=>w.assets.website_url=null);
 const menu=replacementMenu(page),regenerate=menu.getByRole('menuitem',{name:'Regenerate from website',exact:true});
 await replacementTrigger(page).click();
 await expect(regenerate).toBeDisabled();
 await expect(regenerate).toHaveAccessibleDescription('Save a website URL in Website and logos first.');
 await expect(menu.getByRole('menuitem',{name:'Reset to defaults',exact:true})).toBeEnabled();
 await menu.press('Escape');
 await assets(page).getByRole('textbox',{name:'Website URL',exact:true}).fill('https://new.example.org');
 await replacementTrigger(page).click();
 await expect(regenerate).toBeDisabled();
 expect(writes(wire)).toHaveLength(0);
});
test('Brand reset remains reachable by keyboard when the saved website cannot be verified',async({context,page})=>{
 await page.setViewportSize({width:320,height:844});
 const wire=await setup(context,page,w=>w.assetsReadStatus=503);
 const trigger=replacementTrigger(page),menu=replacementMenu(page);
 await trigger.press('ArrowDown');
 const regenerate=menu.getByRole('menuitem',{name:'Regenerate from website',exact:true});
 const reset=menu.getByRole('menuitem',{name:'Reset to defaults',exact:true});
 await expect(regenerate).toBeDisabled();
 await expect(regenerate).toHaveAccessibleDescription('Reload the profile to verify the saved website.');
 await expect(reset).toBeEnabled();
 await expect(reset).toBeInViewport({ratio:1});
 await menu.press('Enter');
 const confirmation=page.getByRole('alertdialog',{name:'Reset brand profile',exact:true});
 await expect(confirmation).toBeVisible();
 expect(writes(wire)).toHaveLength(0);
 await page.keyboard.press('Escape');
 await expect(confirmation).toBeHidden();
 await expect(trigger).toBeFocused();
 await expect(input(page,'Company name')).toHaveValue('Fictitious Company');
});
test('Brand structured profile fields save through the actual SDK and Core-shaped payload while assets remain separate',async({context,page})=>{
 const wire=await setup(context,page);await input(page,'Company name').fill('Structured fixture company');await input(page,'Overview').fill('A saved structured profile.');await profile(page).getByRole('group',{name:'Colors',exact:true}).getByRole('button',{name:'Add color',exact:true}).click();await expect(profile(page).getByRole('group',{name:'Colors 1',exact:true})).toBeFocused();await profileRow(page).getByRole('textbox',{name:'Name',exact:true}).fill('Primary blue');await expect(profile(page).getByRole('list',{name:'Colors',exact:true}).getByRole('listitem')).toHaveCount(1);await chooseColor(page,'Colors 1','#123456');await profileRow(page).getByRole('textbox',{name:'Description',exact:true}).fill('For primary actions');
 await profile(page).getByRole('group',{name:'Color blends',exact:true}).getByRole('button',{name:'Add color blend',exact:true}).click();await profileRow(page,'Color blends 1').getByRole('textbox',{name:'Blend name',exact:true}).fill('Dawn');for(const [i,name,hex] of [[1,'Start','#123456'],[2,'End','#abcdef']] as const){await profileRow(page,`Color blends 1 · Stops ${i}`).getByRole('textbox',{name:'Name',exact:true}).fill(name);await chooseColor(page,`Color blends 1 · Stops ${i}`,hex);}
 await expect(profile(page).getByRole('group',{name:'Color blends 1 · Stops',exact:true}).getByRole('button',{name:'Remove stop 1',exact:true})).toBeDisabled();await profile(page).getByRole('group',{name:'Color usage rules',exact:true}).getByRole('button',{name:'Add usage rule',exact:true}).click();await input(page,'Usage rule 1').fill('Use blue for primary actions.');
 await profileRow(page,'Fonts').getByRole('button',{name:'Add font',exact:true}).click();
 const font=profileRow(page,'Fonts 1');
 await expect(profile(page).getByRole('heading',{name:/^Typography\b/})).toHaveCount(1);
 await expect(font.getByText(/^.+\d+\s*·\s*/)).toHaveCount(0);
 await font.getByRole('textbox',{name:'Font family',exact:true}).fill('Inter');
 await expect(font.getByRole('textbox',{name:'Weight 1',exact:true})).toHaveValue('400');
 await expect(font.getByRole('heading',{name:'Fonts',exact:true})).toBeVisible();
 await expect(font.getByRole('button',{name:'Remove weight 1',exact:true})).toBeDisabled();
 await profileRow(page,'Text styles').getByRole('button',{name:'Add text style',exact:true}).click();
 const style=profileRow(page,'Text styles 1');
 await style.getByRole('textbox',{name:'Font family',exact:true}).fill('Inter');
 await style.getByRole('textbox',{name:'Weight',exact:true}).fill('500');
 await style.getByRole('spinbutton',{name:'Size (px)',exact:true}).fill('32');
 for(const name of ['Social links','Company links']){
   await profileRow(page,name).getByRole('button',{name:'Add link',exact:true}).click();
   const link=profileRow(page,`${name} 1`);
   await link.getByRole('textbox',{name:'Label',exact:true}).fill(name==='Social links'?'Social profile':'Company site');
   await link.getByRole('textbox',{name:'URL',exact:true}).fill('https://example.org/about');
 }
 await input(page,'Hero image URL').fill('https://example.org/hero.png');await profile(page).getByRole('group',{name:'Design tokens · Corner radii in pixels',exact:true}).getByRole('button',{name:'Add radius',exact:true}).click();await profile(page).getByRole('spinbutton',{name:'Radius 1',exact:true}).fill('8');await profile(page).getByRole('group',{name:'Design tokens · Spacing in pixels',exact:true}).getByRole('button',{name:'Add spacing',exact:true}).click();await profile(page).getByRole('spinbutton',{name:'Spacing 1',exact:true}).fill('16');await profile(page).getByRole('group',{name:'Design tokens · Shadow tokens',exact:true}).getByRole('button',{name:'Add shadow token',exact:true}).click();await input(page,'Shadow token 1').fill('0 2px 8px rgba(0,0,0,0.1)');
 await test.step('Save the structured profile and verify the SDK payload', async () => {
   await save(page).click();
   await expect(profile(page).getByRole('status').filter({hasText:'Brand profile saved.'})).toBeVisible();
   await expect(profile(page).getByRole('heading',{name:'Brand profile',exact:true})).toBeFocused();
   expect(writes(wire)).toHaveLength(1);
   expect(writes(wire)[0]!.body).toMatchObject({
     company_name:'Structured fixture company',
     colors:[{role:'key',name:'Primary blue',hex:'#123456',description:'For primary actions'}],
     color_blends:[{name:'Dawn',stops:[{name:'Start',hex:'#123456'},{name:'End',hex:'#abcdef'}]}],
     design_tokens:{radius_px:[8],spacing_px:[16],shadow_tokens:['0 2px 8px rgba(0,0,0,0.1)']},
   });
   expect(wire.assets.logo_url).toBe('https://example.org/logo.svg');
   expect(wire.calls.every(c=>!c.headers.has('x-agentflow-scope-id'))).toBe(true);
 });
 await test.step('Discard the draft and verify the saved profile after reload', async () => {
   await input(page,'Overview').fill('Unsaved after successful save');
   await expect(profile(page).getByRole('status').filter({hasText:'Unsaved profile edits.'})).toBeVisible();
   await expect(profile(page).getByRole('status').filter({hasText:'Brand profile saved.'})).toHaveCount(0);
   const picker=colorPicker(page,'Colors 1');
   await picker.getByRole('button',{name:/^Color #/}).click();
   await picker.getByRole('textbox',{name:'Hex color',exact:true}).fill('#654321');
   await profile(page).getByRole('button',{name:'Clear profile edits',exact:true}).click();
   await expect(input(page,'Overview')).toHaveValue('A saved structured profile.');
   await expect(picker.getByRole('textbox',{name:'Hex color',exact:true})).toHaveCount(0);
   await expect(picker.getByRole('button',{name:'Color #123456',exact:true})).toBeVisible();
   await expect(save(page)).toHaveCount(0);
   await page.reload({waitUntil:'domcontentloaded'});
   await expect(input(page,'Company name')).toHaveValue('Structured fixture company',{timeout:15000});
 });
});
test('Brand removing a color discards its open picker draft even when the next row has the same swatch',async({context,page})=>{
 const wire=await setup(context,page,w=>{
   w.profile.colors=[{role:'key',name:'Primary blue',hex:'#123456'},{role:'base',name:'Secondary blue',hex:'#123456'}];
 });
 const picker=colorPicker(page,'Colors 1');
 await picker.getByRole('button',{name:/^Color #/}).click();
 await picker.getByRole('textbox',{name:'Hex color',exact:true}).fill('#abcdef');
 await profile(page).getByRole('button',{name:'Remove color 1',exact:true}).click();
 await expect(profileRow(page).getByRole('textbox',{name:'Name',exact:true})).toHaveValue('Secondary blue');
 await expect(picker.getByRole('textbox',{name:'Hex color',exact:true})).toHaveCount(0);
 await save(page).click();
 await expect(profile(page).getByRole('status').filter({hasText:'Brand profile saved.'})).toBeVisible();
 expect(writes(wire)[0]!.body.colors).toMatchObject([{name:'Secondary blue',hex:'#123456'}]);
});
test('Brand nested validation blocks invalid colors and numbers without dispatching any profile write',async({context,page})=>{
 const wire=await setup(context,page);
 const colors=profile(page).getByRole('group',{name:'Colors',exact:true});
 await colors.getByRole('button',{name:'Add color',exact:true}).click();
 await profileRow(page).getByRole('textbox',{name:'Name',exact:true}).fill('Brand blue');
 const picker=colorPicker(page,'Colors 1');
 await picker.getByRole('button',{name:/^Color #/}).click();
 const hex=picker.getByRole('textbox',{name:'Hex color',exact:true});
 await hex.fill('#abc');
 await picker.getByRole('button',{name:'Use color',exact:true}).click();
 await expect(hex).toHaveAttribute('aria-invalid','true');
 await expect(picker.getByRole('button',{name:'Color #000000',exact:true})).toBeVisible();
 expect(writes(wire)).toHaveLength(0);
 await hex.fill('#123456');
 await picker.getByRole('button',{name:'Use color',exact:true}).click();
 await expect(picker.getByRole('textbox',{name:'Hex color',exact:true})).toHaveCount(0);
 await profile(page).getByRole('group',{name:'Design tokens · Corner radii in pixels',exact:true}).getByRole('button',{name:'Add radius',exact:true}).click();
 await profile(page).getByRole('spinbutton',{name:'Radius 1',exact:true}).fill('257');
 await expect(save(page)).toBeDisabled();
 expect(writes(wire)).toHaveLength(0);
});
test('Brand conflicting profile edits rebase untouched current values and preserve the independent asset draft',async({context,page},info)=>{
 const wire=await setup(context,page);await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/local-icon.svg');await input(page,'Company name').fill('My retained company');wire.profile.company_name='Concurrent company';wire.profile.overview='Concurrent untouched overview';await save(page).click();await expect(profile(page).getByRole('heading',{name:'Current saved profile',exact:true})).toBeVisible();await expect(input(page,'Company name')).toHaveValue('My retained company');await expect(input(page,'Overview')).toHaveValue('Concurrent untouched overview');expect(writes(wire)).toHaveLength(0);await page.screenshot({path:info.outputPath('standalone-brand-profile-conflict.png'),fullPage:true});await profile(page).getByRole('button',{name:'Use my profile edits',exact:true}).click();await expect(profile(page).getByRole('status').filter({hasText:'Brand profile saved.'})).toBeVisible();expect(writes(wire)[0]!.body).toEqual({company_name:'My retained company'});await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/local-icon.svg');
});
test('Brand regeneration and reset require confirmation and cancellation retains both independently dirty forms',async({context,page},info)=>{
 const wire=await setup(context,page);
 const trigger=replacementTrigger(page),menu=replacementMenu(page);
 await expect(menu).toBeHidden();
 await trigger.press('ArrowDown');
 await expect(menu).toBeFocused();
 await expect(menu.getByRole('menuitem')).toHaveText(['Regenerate from website','Reset to defaults']);
 await menu.press('Escape');
 await expect(trigger).toBeFocused();
 await expect(menu).toBeHidden();
 await input(page,'Overview').fill('Retained profile draft');
 await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/retained.svg');
 await trigger.press('ArrowDown');
 await menu.press('Enter');
 await expect(regenerateDialog(page)).toBeVisible();
 await expect(menu).toBeHidden();
 await regenerateDialog(page).getByRole('button',{name:'Cancel',exact:true}).click();
 await expect(trigger).toBeFocused();
 await expect(input(page,'Overview')).toHaveValue('Retained profile draft');
 await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/retained.svg');
 await page.setViewportSize({width:390,height:844});
 await trigger.click();
 const reset=menu.getByRole('menuitem',{name:'Reset to defaults',exact:true});
 await expect(reset).toBeInViewport();
 await page.screenshot({path:info.outputPath('replace-profile-menu.png')});
 await reset.click();
 const resetDialog=page.getByRole('alertdialog',{name:'Reset brand profile',exact:true});
 await expect(resetDialog).toBeVisible();
 await resetDialog.getByRole('button',{name:'Cancel',exact:true}).click();
 await expect(trigger).toBeFocused();
 await expect(input(page,'Overview')).toHaveValue('Retained profile draft');
 await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/retained.svg');
 expect(writes(wire)).toHaveLength(0);
});
test('Brand confirmed reset clears only the canonical profile, retaining saved and local asset values',async({context,page})=>{
 const wire=await setup(context,page);await input(page,'Overview').fill('Local profile edit');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/retained.svg');await chooseReplacement(page,'Reset to defaults');await page.getByRole('alertdialog',{name:'Reset brand profile',exact:true}).getByRole('button',{name:'Reset profile',exact:true}).click();await expect(profile(page).getByRole('status').filter({hasText:'Brand profile reset to defaults.'})).toBeVisible();await expect(input(page,'Company name')).toHaveValue('');await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/retained.svg');expect(wire.assets.logo_url).toBe('https://example.org/logo.svg');expect(writes(wire).map(c=>c.path.split('/').at(-1))).toEqual(['reset']);
});
test('Brand a lost regeneration acknowledgment stays unknown until explicit stable read-only adoption and never repeats generation',async({context,page},info)=>{
 const wire=await setup(context,page,w=>w.lost='regenerate');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/retained.svg');await input(page,'Overview').fill('Retained old draft');await chooseReplacement(page,'Regenerate from website');await regenerateDialog(page).getByRole('button',{name:'Replace profile',exact:true}).click();const check=profile(page).getByRole('button',{name:'Check saved profile',exact:true});await expect(check).toBeVisible();await expect(assets(page).getByRole('button',{name:'Save assets',exact:true})).toBeDisabled();await check.click();await expect(check).toBeVisible();await expect(input(page,'Overview')).toHaveValue('Retained old draft');await expect(input(page,'Current Company name')).toHaveValue('Generated fixture company');await page.screenshot({path:info.outputPath('standalone-brand-profile-uncertain.png'),fullPage:true});expect(writes(wire)).toHaveLength(1);wire.profile.overview='Changed after review';wire.profile.updated_at='2026-11-19T15:00:00.123999Z';await profile(page).getByRole('button',{name:'Use current saved profile',exact:true}).click();await expect(profile(page).getByRole('alert').filter({hasText:'Saved values changed again.'})).toBeVisible();await expect(input(page,'Current Overview')).toHaveValue('Changed after review');await expect(check).toBeVisible();await profile(page).getByRole('button',{name:'Use current saved profile',exact:true}).click();await expect(input(page,'Company name')).toHaveValue('Generated fixture company');await expect(input(page,'Overview')).toHaveValue('Changed after review');await expect(check).toHaveCount(0);expect(writes(wire)).toHaveLength(1);
});
test('Brand one navigation and Back decision preserves both drafts on cancel and discards both only after confirmation',async({context,page})=>{
 const wire=await setup(context,page);await page.getByRole('link',{name:'About You',exact:true}).click();await expect(page.getByRole('textbox',{name:'Nickname',exact:true})).toHaveValue('');await page.getByRole('link',{name:'Brand',exact:true}).click();await expect(input(page,'Company name')).toHaveValue('Fictitious Company');await input(page,'Overview').fill('Profile draft');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/both.svg');await page.goBack();await page.getByRole('button',{name:'Keep editing',exact:true}).click();await expect(input(page,'Overview')).toHaveValue('Profile draft');await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveValue('https://example.org/both.svg');await page.goBack();await page.getByRole('button',{name:'Discard local edits and leave',exact:true}).click();await expect(page).toHaveURL(/\/context\/about-you/);expect(writes(wire)).toHaveLength(0);
});
test('Brand a profile owner change clears both private forms before any write can be dispatched',async({context,page})=>{
 const wire=await setup(context,page);await input(page,'Overview').fill('Private former profile');await assets(page).getByRole('textbox',{name:'Icon URL',exact:true}).fill('https://example.org/private.svg');wire.owner='replacement-user';await save(page).click();await expect(input(page,'Overview')).toHaveCount(0);await expect(assets(page).getByRole('textbox',{name:'Icon URL',exact:true})).toHaveCount(0);expect(writes(wire)).toHaveLength(0);
});
test('Brand narrow RTL keeps repeatable fields, keyboard access and reduced-motion layout within the viewport',async({context,page},info)=>{
 await setup(context,page);await page.setViewportSize({width:390,height:844});await page.emulateMedia({reducedMotion:'reduce'});await page.evaluate(()=>document.documentElement.dir='rtl');await profile(page).getByRole('group',{name:'Colors',exact:true}).getByRole('button',{name:'Add color',exact:true}).click();await expect(profile(page).getByRole('group',{name:'Colors 1',exact:true})).toBeFocused();await page.keyboard.press('Tab');await expect(profileRow(page).getByRole('combobox',{name:'Role',exact:true})).toBeFocused();await profileRow(page).getByRole('textbox',{name:'Name',exact:true}).fill('لون العلامة');await colorPicker(page,'Colors 1').getByRole('button',{name:/^Color #/}).press('Enter');
 const picker=colorPicker(page,'Colors 1');
 await picker.getByRole('slider',{name:'Brightness',exact:true}).press('End');
 await picker.getByRole('slider',{name:'Saturation',exact:true}).press('End');
 await picker.getByRole('button',{name:'Use color',exact:true}).press('Enter');
 await expect(picker.getByRole('button',{name:'Color #ff0000',exact:true})).toBeVisible();
 await save(page).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:test.info().outputPath('brand-profile-narrow-rtl.png'),fullPage:true});
});

test('removing a brand image requires confirmation and preserves the profile draft',async({context,page})=>{
 const wire=await setup(context,page,w=>{w.media=['logos/'+'a'.repeat(64)+'-mark.png']});
 const company=input(page,'Company name');
 await company.fill('Unsaved name');
 const remove=page.getByRole('button',{name:'Remove mark.png'});
 await remove.click();
 const confirmation=page.getByRole('alertdialog',{name:'Remove image?'});
 await expect(confirmation).toContainText('mark.png');
 await confirmation.getByRole('button',{name:'Cancel',exact:true}).click();
 await expect(remove).toBeFocused();
 expect(wire.media).toHaveLength(1);
 await remove.click();
 await confirmation.getByRole('button',{name:'Remove',exact:true}).click();
 await expect.poll(()=>wire.media).toEqual([]);
 await expect(remove).toHaveCount(0);
 await expect(company).toHaveValue('Unsaved name');
});

test('Brand palette controls align at desktop width and keep usable space on mobile',async({context,page})=>{
 await setup(context,page,w=>{
  w.profile.colors=[{role:'key',name:'Deep green',hex:'#123456',description:'Primary background'},{role:'base',name:'White',hex:'#ffffff'}];
 });
 const row=profileRow(page);
 for(const width of [1360,390,320]){
  await page.setViewportSize({width,height:850});
  const name=row.getByRole('textbox',{name:'Name',exact:true});
  const description=row.getByRole('textbox',{name:'Description',exact:true});
  const swatch=row.getByRole('button',{name:'Color #123456',exact:true});
  const role=row.getByRole('combobox');
  await expect(swatch).toBeVisible();
  await expect.poll(async()=>{
   const [a,b,c,d]=await Promise.all([role,name,swatch,description].map(locator=>locator.evaluate(el=>{
    const {left,right,top,width,height}=el.getBoundingClientRect();
    return {left,right,top,width,center:top+height/2};
   })));
   return b!.width>100 && d!.width>=b!.width && (width===320 ? b!.top<c!.top && Math.abs(b!.left-c!.left)<2 : b!.right<c!.left && Math.abs(b!.center-c!.center)<3) &&
    (width<500? a!.top<b!.top && Math.abs(a!.left-b!.left)<2:Math.abs(a!.center-b!.center)<3);
  }).toBe(true);
  const before=await swatch.boundingBox();
  await swatch.click();
  const editor=row.getByRole('slider',{name:'Hue'});
  await expect(editor).toBeVisible();
  expect((await editor.boundingBox())!.width).toBeGreaterThan(60);
  expect((await swatch.boundingBox())!.x).toBeCloseTo(before!.x,0);
  await editor.press('Escape');
  await expect(editor).toHaveCount(0);
 }
});

test('template upload remains readable on mobile and requires approval to reuse artwork', async ({ context, page }) => {
  await page.setViewportSize({ width: 360, height: 780 });
  await setup(context, page);
  const file = page.locator('input[aria-label="Upload Reusable templates"]');
  const chooser = page.locator('acorn-file-upload').filter({ has: file }).getByRole('button');
  await expect(chooser).toBeVisible();
  expect(await chooser.evaluate(button => {
    const bounds = button.getBoundingClientRect();
    const label = document.createRange();
    label.selectNodeContents(button);
    const text = label.getBoundingClientRect();
    return text.left >= bounds.left && text.right <= bounds.right && bounds.right <= innerWidth &&
      text.height <= parseFloat(getComputedStyle(button).lineHeight) + 1;
  })).toBe(true);
  await file.setInputFiles({ name: 'sample.pptx', mimeType: 'application/vnd.openxmlformats-officedocument.presentationml.presentation', buffer: Buffer.from('test') });
  const dialog = page.getByRole('alertdialog');
  await expect(dialog).toContainText('reuse slide content and embedded artwork');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
});
