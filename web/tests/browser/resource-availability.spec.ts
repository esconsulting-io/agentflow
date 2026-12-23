import { expect, test } from '@playwright/test';

test('availability saves an override, cancels a reset and restores inheritance', async ({page}) => {
  await page.setViewportSize({width:1440,height:960});
  await page.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});
  });
  await page.goto('/configuration/agents');
  const row = page.getByRole('row',{name:/Customer Support/});
  const button = row.getByRole('button',{name:/Customer Support availability/});
  await expect(button).toHaveText('On');
  await button.click();
  await page.getByRole('switch',{name:'Available: Customer Support'}).click();
  await page.getByRole('button',{name:'Save',exact:true}).click();
  await expect(button).toHaveAccessibleName('Customer Support availability, Off');
  await expect(button).toBeFocused();
  await button.locator('[data-app-icon="availability.override"]').hover();
  await expect(page.getByText(/Overridden for Customer success/)).toBeVisible();
  await expect(button).toHaveAttribute('aria-description',/On from Atlas/);
  await button.click();
  await page.getByText('Use inherited setting').click();
  await page.getByRole('button',{name:'Cancel',exact:true}).click();
  await expect(button).toHaveAccessibleName('Customer Support availability, Off');
  await button.click();
  await page.getByText('Use inherited setting').click();
  await page.screenshot({path:test.info().outputPath('reset.png')});
  await page.getByRole('button',{name:'Reset to On'}).click();
  await expect(button).toHaveText('On');
  await expect(button).not.toHaveAttribute('aria-description',/Overridden/);
  await expect(page).toHaveURL(/configuration\/agents$/);
});

for(const resource of ['skills','artifacts','guardrails','tools','mentions']){
  test(resource+' availability opens in place and cancels without changing the row',async({page})=>{
    await page.setViewportSize({width:1440,height:940});
    await page.route('**/api/runtime-config',async route=>{
      const config=await (await route.fetch()).json();
      await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});
    });
    await page.goto('/configuration/'+resource);
    const trigger=page.locator('button[data-acorn-popover-trigger][aria-label*=" availability, "]:visible').first();
    await expect(trigger).toBeVisible();
    const before=await trigger.getAttribute('aria-label');
    await trigger.click();
    const editor=page.getByRole('dialog',{name:/availability/i});
    await expect(editor).toBeVisible();
    await editor.getByRole('switch').click();
    await editor.getByRole('button',{name:'Cancel'}).click();
    await expect(trigger).toHaveAttribute('aria-label',before!);
    await expect(editor).toBeHidden();
  });
}
