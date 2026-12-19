import {expect,type Page} from '@playwright/test';

export async function addMcpVia(page:Page,method:'From catalog'|'Custom'){
 const add=page.getByRole('button',{name:'Add MCP',exact:true});
 await expect(add).toBeEnabled();await add.click();
 await page.getByRole('menu',{name:'Add MCP',exact:true}).getByRole('menuitem',{name:method,exact:true}).click();
 return add;
}
