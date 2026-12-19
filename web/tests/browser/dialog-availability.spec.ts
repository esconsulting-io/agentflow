import {expect,test} from '@playwright/test';
import {installTools} from './tools-fixture';

test('retained closed dialogs allow hidden parents while unavailable opening stays blocked',async({page})=>{
 const warnings:string[]=[];
 page.on('console',message=>{if(message.type()==='warning'&&message.text().startsWith('acorn-dialog:'))warnings.push(message.text());});
 await installTools(page);await page.goto('/configuration/tools');
 await expect(page.getByRole('table',{name:'Tools',exact:true})).toBeVisible();
 await page.evaluate(()=>{
  const parent=document.createElement('div');parent.id='dialog-availability-contract';parent.hidden=true;
  parent.innerHTML='<acorn-dialog><button type="button" data-acorn-dialog-trigger>Open contract dialog</button><section data-acorn-dialog-content><header><h2 data-acorn-dialog-title>Dialog availability contract</h2></header><div data-acorn-dialog-body>Retain this dialog while its parent is hidden.</div><footer><button type="button" data-acorn-dialog-close>Close contract dialog</button></footer></section></acorn-dialog>';
  document.body.append(parent);
 });
 const host=page.locator('#dialog-availability-contract acorn-dialog');
 await expect(host).toHaveJSProperty('open',false);
 await page.evaluate(()=>new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
 expect(warnings).toEqual([]);

 await host.evaluate(element=>(element as HTMLElement&{open:boolean}).open=true);
 await expect.poll(()=>warnings).toEqual(['acorn-dialog: An unavailable host cannot open a Dialog.']);
 await expect(page.getByRole('dialog',{name:'Dialog availability contract',exact:true})).toHaveCount(0);
 await host.evaluate(element=>{(element as HTMLElement&{open:boolean}).open=false;element.parentElement!.hidden=false;});
 const trigger=page.getByRole('button',{name:'Open contract dialog',exact:true});
 await trigger.click();
 const dialog=page.getByRole('dialog',{name:'Dialog availability contract',exact:true});
 await expect(dialog).toBeVisible();
 await dialog.getByRole('button',{name:'Close contract dialog',exact:true}).click();
 await expect(dialog).toHaveCount(0);await expect(trigger).toBeFocused();
 expect(warnings).toHaveLength(1);
 await page.locator('#dialog-availability-contract').evaluate(element=>element.remove());
});
