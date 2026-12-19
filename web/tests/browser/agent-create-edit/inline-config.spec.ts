import { test, expect, connect, openSpecialist, wirePaths } from "./helpers";

test("clearing inline Config preserves an Instructions draft and makes no writes", async ({ context, page }) => {
  const { api } = await connect(context, page);
  await openSpecialist(page, "instructions");
  await page.getByRole("button", { name: "Edit agent", exact: true }).click();
  const instructions = page.getByRole("textbox", { name: "Agent instructions", exact: true });
  await instructions.fill("Keep this separate Instructions draft.");
  const navigation = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await navigation.getByRole("link", { name: "Agent Settings", exact: true }).click();
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  const saved = await description.inputValue();
  const since = api.calls.length;
  await description.fill("Discard only this Config draft.");
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(page.getByText("There are unsaved changes", { exact: true })).toHaveCount(0);
  await expect(description).toHaveValue(saved);
  await navigation.getByRole("link", { name: /^Instructions/ }).click();
  await expect(instructions).toHaveValue("Keep this separate Instructions draft.");
  expect(api.calls.slice(since).filter(call => call.method !== "GET")).toEqual([]);
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await expect.poll(() => api.state.block.body).toBe("Keep this separate Instructions draft.");
  await expect(instructions).toHaveValue("Keep this separate Instructions draft.");
  expect(api.calls.slice(since).some(call => call.method === "PATCH" && call.path === wirePaths.specialist)).toBe(false);
});

test("Clear waits for an unconfirmed Config save to be checked", async ({ context, page }) => {
  const { api } = await connect(context, page);
  await openSpecialist(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  const clear = page.getByRole("button", { name: "Clear", exact: true });
  const save = page.getByRole("button", { name: "Save config", exact: true });
  const draft = "Helps customers reschedule appointments.";
  api.failAfter({ write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` });
  const since = api.calls.length;
  await description.fill(draft);
  await save.click();
  await expect(page.getByRole("alert")).toContainText("Couldn’t confirm the save");
  await expect(description).toHaveValue(draft);
  await expect(clear).toBeDisabled();
  await save.click();
  await expect(save).toHaveCount(0);
  await expect(description).toHaveValue(draft);
  expect(api.calls.slice(since).filter(call => call.method === "PATCH" && call.path === wirePaths.specialist)).toHaveLength(1);
});
