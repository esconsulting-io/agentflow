import {expect,type Page} from '@playwright/test';

/** Enter the explicit whole-agent editor; Config itself is already editable. */
export async function enterAgentEdit(page:Page){
  const edit=page.getByRole('button',{name:'Edit agent',exact:true});
  if(!new URL(page.url()).pathname.endsWith('/config')){await edit.click();return;}
  const configURL=page.url();
  await expect(page.getByRole('textbox',{name:'Name (required)',exact:true})).toBeEditable();
  const navigation=page.getByRole('navigation',{name:'Agent sections',exact:true});
  async function section(label:string|RegExp){
    const desktop=navigation.getByRole('link',{name:label,exact:typeof label==='string'});
    if(await desktop.isVisible()){await desktop.click();return;}
    await page.getByRole('button',{name:'Open navigation',exact:true}).click();
    await page.getByRole('navigation',{name:'Mobile workspace navigation',exact:true}).getByRole('link',{name:label,exact:typeof label==='string'}).click();
  }
  await section(/^Instructions/);
  await expect(edit).toBeVisible();await edit.click();
  // Return to the original Config history entry; setup must not add a second visit to Config.
  await page.goBack();await expect(page).toHaveURL(configURL);
  await page.getByRole('textbox',{name:'Name (required)',exact:true}).evaluate(node=>node.focus({preventScroll:true}));
}

export async function expectAgentReadState(page:Page,focused=false){
  await expect(page.getByRole('button',{name:'Save changes',exact:true})).toHaveCount(0);
  const target=new URL(page.url()).pathname.endsWith('/config')?page.getByRole('textbox',{name:'Name (required)',exact:true}):page.getByRole('button',{name:'Edit agent',exact:true});
  await expect(target).toBeVisible();
  if(new URL(page.url()).pathname.endsWith('/config'))await expect(target).toBeEditable();
  if(focused)await expect(target).toBeFocused();
}
