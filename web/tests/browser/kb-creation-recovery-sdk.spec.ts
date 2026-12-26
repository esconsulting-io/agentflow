import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { connect } from "./sdk-workspace-fixture";
import { productId } from "../fixtures/sdk-agents-api";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { creationJob } from "../fixtures/knowledge-base-recovery";
import { clickSettledClose } from "./drawer-actions";
const panel = (page: Page) =>
  page.locator('acorn-drawer[open] [data-collection-detail="Creation activity"]');
async function setup(context: BrowserContext, page: Page) {
  const wire = { owner: "sdk-user", status: 200, calls: [] as URL[] };
  await connect(
    context,
    page,
    `provider=standalone&scopeType=product&scopeId=${productId}`,
    (api) => {
      hierarchy(api);
      api.knowledgeBases.push({
        id: creationJob().metadata.config.kb_id,
        name: "Port Cedar",
        file_count: 1,
        chunk_count: 1,
        processing_status: "ready",
        requires_refresh: false,
      });
      const fallback = api.fetcher;
      api.fetcher = async (input, init) => {
        const url = new URL(String(input));
        if (url.pathname.endsWith("/settings"))
          return Response.json({ settings: {}, user_id: wire.owner, tenant_name: "sdk-tenant" });
        if (url.pathname !== "/api/agentflow/api/v1/batches") return fallback(input, init);
        wire.calls.push(url);
        const website = url.searchParams.get("operation") === "kb_refresh",
          second = url.searchParams.has("cursor");
        const job = creationJob(productId);
        if (website) {
          job.metadata.operation = "kb_refresh";
          job.status = "processing";
          job.progress.percent = 40;
        }
        if (second) job.metadata.config.creation = false;
        return Response.json(
          {
            jobs: website ? [job] : [job, creationJob("foreign")],
            has_more: !website && !second,
            next_cursor: website || second ? null : "opaque+cursor",
          },
          { status: wire.status },
        );
      };
    },
    "/context/knowledge-bases",
  );
  await page.getByRole("button", { name: "Creation activity", exact: true }).click();
  return wire;
}
test("KB title shows only the create action and the activity launcher remains available", async ({
  context,
  page,
}) => {
  await setup(context, page);
  await clickSettledClose(
    panel(page).getByRole("button", { name: "Close creation activity", exact: true }),
  );

  const title = page.locator("acorn-content-section").filter({
    has: page.getByRole("heading", { name: "Knowledge bases", level: 2, exact: true }),
  });
  await expect(title.getByRole("button")).toHaveText(["Create Knowledge Base"]);
  const activity = page.getByRole("button", { name: "Creation activity", exact: true });
  await expect(activity).toBeFocused();
  await activity.press("Enter");
  await expect(panel(page)).toBeVisible();
});
test("Creation history survives reopen, excludes rebuilds and foreign jobs, and resets cursors for websites", async ({
  context,
  page,
}) => {
  const wire = await setup(context, page),
    drawer = panel(page);
  await expect(drawer.getByRole("heading", { level: 3 })).toHaveText(["Port Cedar"]);
  await expect(drawer.getByText(/Completed/)).toBeVisible();
  expect(wire.calls[0]!.searchParams.get("operation")).toBe("kb_reindex");
  await drawer.getByRole("button", { name: "Next page" }).click();
  await expect(drawer.getByText("No creations on this page.")).toBeVisible();
  expect(wire.calls.at(-1)!.searchParams.get("cursor")).toBe("opaque+cursor");
  await drawer.getByRole("tab", { name: "Websites" }).click();
  await expect(drawer.getByText(/Processing 40%/)).toBeVisible();
  expect(wire.calls.at(-1)!.searchParams.has("cursor")).toBe(false);
  await clickSettledClose(drawer.getByRole("button", { name: "Close creation activity" }));
  await page.getByRole("button", { name: "Creation activity", exact: true }).click();
  await expect(drawer.getByText(/Completed/)).toBeVisible();
});
test("Refresh clears stale results on failure and a changed actor cannot see the prior history", async ({
  context,
  page,
}) => {
  const wire = await setup(context, page),
    drawer = panel(page);
  await expect(drawer.getByText("Port Cedar")).toBeVisible();
  wire.status = 500;
  await drawer.getByRole("button", { name: "Refresh activity" }).click();
  await expect(drawer.getByRole("alert")).toBeVisible();
  await expect(drawer.getByText("Port Cedar")).toHaveCount(0);
  wire.status = 200;
  await drawer.getByRole("button", { name: "Retry loading activity" }).click();
  await expect(drawer.getByText("Port Cedar")).toBeVisible();
  wire.owner = "another-user";
  await drawer.getByRole("button", { name: "Refresh activity" }).click();
  await expect(drawer).toHaveCount(0);
  await expect(page.getByText("Reopen the workspace to load Knowledge Bases.")).toBeVisible();
  expect(wire.calls).toHaveLength(3);
});

test("Narrow RTL activity keeps job labels and keyboard navigation accessible", async ({
  context,
  page,
}) => {
  await setup(context, page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => (document.documentElement.dir = "rtl"));
  const drawer = panel(page);
  await expect(drawer.getByText("Port Cedar")).toBeVisible();
  await drawer.getByRole("tab", { name: "Websites" }).press("Enter");
  await expect(drawer.getByText(/Processing 40%/)).toBeVisible();
  expect(await drawer.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Creation activity", exact: true })).toBeFocused();
});
