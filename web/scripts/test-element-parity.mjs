import { expect } from "@playwright/test";
import { workspaceAreas } from "../src/lib/workspace-navigation.ts";

const preview = {
  mode: "preview", app: { name: "Workspace", slug: "workspace" },
  auth: { required: true, provider: null, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
    auth0: { domain: null, clientId: null, audience: null } },
  agentflow: { enabled: false, scopes: [], proxyPath: "/api/agentflow" },
};

async function agentEditor(page) {
  await page.goto("/configuration/agents");
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/agents\/[^/]+\/config$/);
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  const name = page.getByRole("textbox", { name: "Name", exact: true });
  await expect(name).toBeEditable();
  await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();
  await expect(page.getByRole("tab", { name: "Full Preview" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("group", { name: "Published prompt" })).toContainText("Respond directly to the person asking for help.");
  await page.getByRole("button", { name: "Edit agent", exact: true }).click();
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  await page.getByRole("button", { name: "Create block", exact: true }).click();
  const form = page.getByRole("dialog", { name: "New prompt block", exact: true });
  await form.getByRole("textbox", { name: "Block ID" }).fill("booking_policy");
  await form.getByRole("textbox", { name: "Prompt text" }).fill("Confirm the appointment window.");
  await form.getByRole("button", { name: "Add to prompt" }).click();
  await expect(page.getByRole("checkbox", { name: "Booking Policy" })).toBeChecked();
  await page.getByRole("button", { name: "Save changes", exact: true }).click();
  await page.getByRole("tab", { name: "Full Preview" }).click();
  await expect(page.getByRole("group", { name: "Published prompt" })).toContainText("Confirm the appointment window.");
}

async function adminPages(page) {
  const pages = workspaceAreas.filter(area => area.id !== "chat").flatMap(area => area.pages);
  for (const { label, path } of pages) {
    await page.goto(path);
    await expect(page.locator("agentflow-workspace h1:visible").first(), path).toBeVisible();
    if (path === "/configuration/extensions") {
      await expect(page.getByRole("heading", { name: label, level: 1 })).toBeVisible();
      await expect(page.getByText("No extension settings are available.")).toBeVisible();
      await expect(page.getByRole("link", { name: label })).toHaveCount(0);
    } else {
      await expect(page.locator("agentflow-workspace a[aria-current=page]").filter({ hasText: label }).first(), path).toBeAttached();
    }
    await expect(page.locator("iframe")).toHaveCount(0);
    expect(new URL(page.url()).pathname).toBe(path);
    if (path === "/configuration/guardrails") await expect(page.getByText("PII detection", { exact: true }).first()).toBeVisible();
    if (path === "/context/brand") await expect(page.locator("agentflow-workspace input:visible").first()).toBeVisible();
    console.log("Rendered", path);
  }
}

async function advancedChat(page) {
  await page.goto("/advisor");
  await expect(page.getByText("Inspection complete")).toBeVisible();
  await page.locator("agentflow-chat").evaluate(element => {
    const base = element.options.repository;
    const repository = {
      ...base, key: "adv-chat",
      async list() {
        const result = await base.list();
        result.agent.defaultModel = "basic";
        result.conversations[0].defaultModel = "basic";
        return result;
      },
      async models() {
        return [
          { id: "basic", name: "Basic", reasoningEfforts: [] },
          { id: "reasoning", name: "Reasoning", reasoningEfforts: [] },
          { id: "locked", name: "Locked", reasoningEfforts: [], disabledReason: "No provider key" },
        ];
      },
      files: {
        async policy() { return { maxCount: 3, maxBytes: 2048 }; },
        async upload(file, owner) {
          if (owner.conversationId !== "saved" || await file.text() !== "Test notes") throw new Error("Wrong upload");
          return { id: "uploaded", name: file.name, size: file.size, status: "ready" };
        },
      },
      async send(id, text, options) {
        window.submission = { id, text, settings: options.settings };
        options.onAccepted?.();
        const snapshot = await base.load(id);
        snapshot.entries.push({ id: options.messageId, kind: "user", text, status: "completed" },
          { id: "response", kind: "assistant", text: "Notes accepted", status: "completed" });
        return snapshot;
      },
    };
    element.options = { repository, mode: "workspace" };
  });
  const button = name => page.getByRole("button", { name, exact: true });
  await button("Model: Basic").click();
  await button("Model Basic").click();
  await expect(page.getByRole("option", { name: "Reasoning", exact: true })).toBeVisible();
  await expect(page.getByRole("option", { name: "Locked", exact: true })).toHaveCount(0);
  await page.getByRole("option", { name: "Reasoning", exact: true }).click();
  await page.keyboard.press("Escape");
  await button("Add to message").click();
  await page.getByRole("menuitem", { name: "Attach files", exact: true }).click();
  const [picker] = await Promise.all([page.waitForEvent("filechooser"), button("Choose files").click()]);
  await picker.setFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("Test notes") });
  await expect(page.getByText("notes.txt", { exact: true }).first()).toBeVisible();
  await expect.poll(() => page.locator("agentflow-chat").evaluate(el => el.requiresLeaveGuard)).toBe(true);
  await page.getByRole("button", { name: /Inspect.*notes.txt/ }).click();
  await expect(page.getByText("Test notes", { exact: true })).toBeVisible();
  await button("Close file preview").click();
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Read notes");
  await button("Send").click();
  await expect(page.getByText("Notes accepted", { exact: true })).toBeVisible();
  expect(await page.evaluate(() => window.submission)).toMatchObject({
    id: "saved", text: "Read notes", settings: { model: "reasoning", attachmentIds: ["uploaded"] },
  });
}

export async function checkParity(browser, baseURL) {
  const failures = [];
  for (const test of [agentEditor, advancedChat, adminPages]) {
    const page = await browser.newPage({ baseURL, viewport: { width: 1600, height: 1000 } });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on("pageerror", error => { errors.push(error.message); console.error(error.stack); });
    await page.route("**/api/runtime-config", route => route.fulfill({ json: preview }));
    try {
      await test(page);
      await page.close();
      expect(errors).toEqual([]);
      console.log(test.name, "passed");
    } catch (error) {
      console.error(test.name, error.message.slice(0, 900), page.isClosed() ? "" : await page.locator("body").innerText().then(t => t.slice(0, 420)));
      failures.push(error);
    } finally {
      await page.close();
    }
  }
  if (failures.length) throw new AggregateError(failures, "Native parity failures");
}
