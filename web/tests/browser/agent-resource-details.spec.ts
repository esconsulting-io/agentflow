import { viewportValues } from './viewport-lanes';
import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import { clickSettledClose } from './drawer-actions';

const fixture = JSON.parse(await readFile(new URL("../../public/demo/agents.json", import.meta.url), "utf8"));
const agent = "10000000-0000-4000-8000-000000000002";
const skill = (fixture.resources[agent].skills as { name: string; assigned: boolean }[]).find(item => item.assigned)!;

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

for (const viewport of viewportValues([{ name: "desktop", width: 1440, height: 900 }, { name: "narrow", width: 390, height: 844 }], value => value.width)) {
  test(`local/config.agents.resources.opens a modal detail drawer over the assigned list at ${viewport.name} width`, { tag: '@viewport-matrix' }, async ({ page }) => {
    const warnings: string[] = [];
    page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("Vue warn"))) warnings.push(message.text()); });
    await page.setViewportSize(viewport);
    await page.goto(`/configuration/agents/${agent}/skills`);
    const trigger = page.getByRole("button", { name: `View ${skill.name} details`, exact: true });
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
    const split = page.locator("acorn-split-layout.agents-workspace-split");
    const drawer = page.getByRole("dialog", { name: skill.name, exact: true });
    const search = page.getByRole("searchbox", { name: "Search assigned skills", exact: true });
    await search.fill(skill.name);
    const collection = page.locator("main.agents-main");
    const originalBounds = await collection.boundingBox();

    await trigger.press("Enter");
    await expect(drawer).toHaveAttribute("aria-modal", "true");
    await expect(split).toHaveAttribute("view", "primary");
    expect(await collection.boundingBox()).toEqual(originalBounds);
    await expect(trigger).toHaveCount(0);
    await expect(drawer.getByRole("heading", { name: skill.name, exact: true })).toBeFocused();
    await expect(drawer.getByText("Resource type", { exact: true })).toBeVisible();
    await expect(drawer.getByText("Skill", { exact: true })).toBeVisible();
    await expect(drawer.getByText("Resource ID", { exact: true })).toHaveCount(0);
    await expect(drawer.getByText((fixture.resources[agent].skills as { id: string; name: string }[]).find(item => item.name === skill.name)!.id)).toHaveCount(0);
    await expect.poll(async () => {
      const bounds = (await drawer.boundingBox())!;
      return Math.round(bounds.x + bounds.width);
    }).toBe(viewport.width);

    if (viewport.name === "desktop") await page.mouse.click(24, 104);
    else await clickSettledClose(drawer.getByRole("button", { name: "Close resource details", exact: true }));
    await expect(drawer).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await expect(search).toHaveValue(skill.name);
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(warnings).toEqual([]);
  });
}
