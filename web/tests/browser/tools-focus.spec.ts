import {test,expect} from '@playwright/test';

// Pin app-owned recovery decisions with native focus and the external dialog
// contract. TP07/TP10 separately exercise the actual Acorn close lifecycle.
test('Tools focus recovery only leaves the owning closed confirmation',async({page})=>{
 await page.route('**/__tools-focus-fixture',route=>route.fulfill({contentType:'text/html',body:'<!doctype html><title>Focus recovery fixture</title><acorn-panel></acorn-panel><button id="other">Another control</button><acorn-confirmation-dialog><button id="keep">Keep editing</button></acorn-confirmation-dialog>'}));
 await page.goto('/__tools-focus-fixture');
 const recover=async(open:boolean,ownsTarget:boolean,unrelated:boolean)=>page.evaluate(async({open,ownsTarget,unrelated})=>{
  const {settleToolsFocus}=await import('/src/lib/tools-focus.ts');
  const panel=document.querySelector('acorn-panel')!,root=panel.shadowRoot??panel.attachShadow({mode:'open'});
  if(!root.firstChild)root.innerHTML='<button aria-label="Close fixture settings">Close</button>';
  const target=root.querySelector('button')!,other=document.getElementById('other')!,keep=document.getElementById('keep')!;
  const confirmation=document.querySelector('acorn-confirmation-dialog') as HTMLElement&{finalFocusElement:HTMLElement};
  confirmation.toggleAttribute('open',open);confirmation.finalFocusElement=ownsTarget?target:other;
  (unrelated?other:keep).focus();
  await settleToolsFocus(target,true,()=>true);
  return{targetFocused:root.activeElement===target,keepFocused:document.activeElement===keep,otherFocused:document.activeElement===other};
 },{open,ownsTarget,unrelated});
 await test.step('the exact closed confirmation returns focus to its shadow-root target',async()=>{expect(await recover(false,true,false)).toEqual({targetFocused:true,keepFocused:false,otherFocused:false});});
 await test.step('an open confirmation retains focus',async()=>{expect(await recover(true,true,false)).toEqual({targetFocused:false,keepFocused:true,otherFocused:false});});
 await test.step('a closed confirmation naming another target retains focus',async()=>{expect(await recover(false,false,false)).toEqual({targetFocused:false,keepFocused:true,otherFocused:false});});
 await test.step('deliberate focus on another control is preserved',async()=>{expect(await recover(false,true,true)).toEqual({targetFocused:false,keepFocused:false,otherFocused:true});});
});
