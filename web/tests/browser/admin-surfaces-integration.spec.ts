import { expect, test } from "@playwright/test";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";

const nestedWorkspace = "provider=demo&scopeType=team&scopeId=support";
const labPages = [
  { link: "Analytics", path: "/lab/analytics", heading: /^(Topic )?Analytics$/ },
  { link: "Evaluations", path: "/lab/evals", heading: /^Evaluations$/ },
  { link: "Explorer", path: "/lab/explorer", heading: /^(Agent )?Explorer$/ },
  { link: "Experiments", path: "/lab/experiments", heading: /^Experiments$/ },
] as const;

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({
      json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } },
    });
  });
});

test("Agent Lab navigation reaches all four pages and retains the selected workspace", async ({ page }) => {
  await page.goto(`/lab/experiments?${nestedWorkspace}`);
  for (const destination of labPages) {
    const nav = page.getByRole("navigation", { name: /^(Agent Lab pages|Area pages)$/ });
    const link = nav.getByRole("link", { name: destination.link, exact: true });
    await expect(link).toHaveAttribute("href", `${destination.path}?${nestedWorkspace}`);
    await link.click({ timeout: 8_000 });
    await expect(page).toHaveURL(url =>
      url.pathname === destination.path &&
      url.searchParams.get("provider") === "demo" &&
      url.searchParams.get("scopeType") === "team" &&
      url.searchParams.get("scopeId") === "support"
    );
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(destination.heading);
    await expect(nav.getByRole("link", { name: destination.link, exact: true })).toHaveAttribute("aria-current", "page");
  }
  await page.goBack();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(/^(Agent )?Explorer$/);
});

test("Chat Configuration and the Agents catalog have separate entries in the same workspace", async ({ page }) => {
  await page.goto(`/configuration/agent?${nestedWorkspace}`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Chat Configuration", { timeout: 8_000 });
  const agents = page.getByRole("navigation", { name: /^(Agent Configuration pages|Area pages)$/ })
    .getByRole("link", { name: "Agents", exact: true });
  await agents.click();
  await expect(page).toHaveURL(url =>
    url.pathname === "/configuration/agents" &&
    url.searchParams.get("scopeId") === "support"
  );
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Agents");
});

test("a Lab bookmark restores the exact hierarchy after reload", async ({ page }) => {
  await page.goto(`/lab/experiments?${nestedWorkspace}`);
  const scope = page.getByRole("button", { name: /^Switch product and scope\. Current:/ }).filter({ visible: true });
  await expect(scope).toHaveAccessibleName(/Atlas \/ Customer success \/ Support$/, { timeout: 8_000 });
  await page.reload();
  await expect(scope).toHaveAccessibleName(/Atlas \/ Customer success \/ Support$/);
});

test("applying a Lab workspace scope keeps the page query and updates the bookmark", async ({ page }) => {
  await page.goto(`/lab/experiments?${nestedWorkspace}&q=guide`);
  const scope = page.getByRole("button", { name: /^Switch product and scope\. Current:/ }).filter({ visible: true });
  await scope.click();
  await page.getByRole("combobox", { name: "Team", exact: true }).click();
  await page.getByRole("option", { name: "Delivery", exact: true }).click();
  await page.getByRole("button", { name: "Apply context", exact: true }).click();
  await expect(scope).toHaveAccessibleName(/Atlas \/ Customer success \/ Delivery$/);
  await expect(page).toHaveURL(url =>
    url.pathname === "/lab/experiments" &&
    url.searchParams.get("scopeId") === "delivery" &&
    url.searchParams.get("q") === "guide"
  );
  await page.reload();
  await expect(scope).toHaveAccessibleName(/Atlas \/ Customer success \/ Delivery$/);
});

test("Lab history restores the scope associated with each bookmarked page", async ({ page }) => {
  await page.goto(`/lab/experiments?${nestedWorkspace}`);
  await page.getByRole("link", { name: "Explorer", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(/^(Agent )?Explorer$/);
  const scope = page.getByRole("button", { name: /^Switch product and scope\. Current:/ }).filter({ visible: true });
  await expect(scope).toHaveAccessibleName(/Atlas \/ Customer success \/ Support$/);
  await scope.click();
  await page.getByRole("combobox", { name: "Team", exact: true }).click();
  await page.getByRole("option", { name: "Delivery", exact: true }).click();
  await page.getByRole("button", { name: "Apply context", exact: true }).click();
  await expect(scope).toHaveAccessibleName(/Delivery$/);
  await page.goBack();
  await expect(scope).toHaveAccessibleName(/Support$/);
  await page.goForward();
  await expect(scope).toHaveAccessibleName(/Delivery$/);
});

test("sign-in returns to a Lab deep link after verifying the selected workspace", async ({ context, page }) => {
  await page.unroute("**/api/runtime-config");
  const { api } = await connect(context, page,
    "provider=standalone&scopeType=squad&scopeId=squad-one&run=run-42", hierarchy, "/lab/evals");
  await expect(page).toHaveURL(url =>
    url.pathname === "/lab/evals" &&
    url.searchParams.get("scopeId") === "squad-one" &&
    url.searchParams.get("run") === "run-42"
  );
  await expect(page.getByRole("button", { name: /Current: Connected product \/ Support \/ Tier 1$/ })).toBeVisible();
  const request = api.calls.find(call => call.path.endsWith("/effective-config"));
  expect(new URLSearchParams(request?.search).get("scope_id")).toBe("squad-one");
});

test("an Analytics feedback link filters Explorer within the selected workspace", async ({ context, page }) => {
  await page.unroute("**/api/runtime-config");
  grantAccessToken(context, { scope: "agentflow:admin" });
  const topic = { id: "integration-topic", name: "Workflow topics", active: true };
  const listRequests: { url: URL; headers: Headers }[] = [];
  const bounds = { start: "", end: "" };
  const day = 86_400_000;
  const rowName = "Conversation from the report";
  await connect(context, page, "provider=standalone&scopeType=division&scopeId=division-support", api => {
    hierarchy(api);
    const fallback = api.fetcher;
    api.fetcher = async (input, init) => {
      const url = new URL(String(input));
      switch (url.pathname.split("/api/v1")[1]) {
        case "/conversation-topics/analytics": {
          bounds.start = url.searchParams.get("start")!;
          bounds.end = url.searchParams.get("end")!;
          const firstDay = new Date(bounds.start);
          const weeks = [];
          const monday = (firstDay.getUTCDay() + 6) % 7;
          for (let date = firstDay.valueOf() - monday * day; date < Date.parse(bounds.end); date += 7 * day) {
            weeks.push(new Date(date).toISOString().slice(0, 10));
          }
          const counts = weeks.map((_, index) => index === 0 ? 1 : 0);
          return Response.json({
            weeks, conversations: counts, classified: counts,
            topics: [{ ...topic, color: "#4285F4", counts, feedback: { positive: 1, negative: 0 } }],
          });
        }
        case "/settings":
          return Response.json({ tenant_name: "integrated-tenant", user_id: null, settings: {} });
        case "/conversation-topics":
          return Response.json({ topics: [topic] });
        case "/conversation-topics/assignments":
          return Response.json({ "conversation-42": [topic] });
        case "/conversations":
          listRequests.push({ url, headers: new Headers(init?.headers) });
          return Response.json({
            conversations: [{
              id: "conversation-42", title: rowName, owner_user_id: "fixture-user", agent_id: "support-agent",
              owner: { id: "fixture-user", name: "Fixture user" }, origin_type: "user_chat", is_active: true,
              created_at: `${bounds.start}T12:00:00Z`, updated_at: `${bounds.start}T12:30:00Z`,
              feedback_summary: { positive: true, negative: false }, creation_scope: { status: "unknown" }, metadata: {},
            }],
            total: 1, limit: 50, offset: 0, has_more: false,
          });
        default:
          return fallback(input, init);
      }
    };
  }, "/lab/analytics");
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = page.getByRole("region", { name: "Feedback by topic", exact: true });
  await feedback.getByRole("tab", { name: "Table", exact: true }).click();
  await feedback.getByRole("link", { name: /Workflow topics: Thumbs up/ }).press("Enter", { timeout: 8_000 });
  await expect(page.getByRole("link", { name: rowName, exact: true })).toBeVisible();
  await expect(page.getByText("Conversations in Connected product / Support", { exact: true })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("scopeId")).toBe("division-support");
  const request = listRequests.at(-1)!;
  expect(Object.fromEntries(request.url.searchParams)).toMatchObject({
    scope: "tenant", topic_id: topic.id, created_from: bounds.start, created_before: bounds.end, feedback: "positive",
  });
  expect(request.headers.get("x-agentflow-scope-provider")).toBe("standalone");
  expect(request.headers.get("x-agentflow-scope-type")).toBe("division");
  expect(request.headers.get("x-agentflow-scope-id")).toBe("division-support");
});

test("Evaluations opens the exact attempt from an Experiment provenance URL", async ({ page }) => {
  await page.goto("/lab/evals?run=demo-onboarding&attempt=answer-2");
  await expect(page.getByText("Consult the onboarding guide.", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "By question", exact: true }).click();
  await page.getByRole("table", { name: "Question results" }).getByRole("button", { name: /GPT-5\.4.*Attempt 1/ }).click();
  await expect(page).toHaveURL(url => url.searchParams.get("answer") === "answer-1" && !url.searchParams.has("attempt"));
});

test("demo Analytics counts and Explorer results use the same conversations", async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-11-20T12:00:00Z"));
  await page.goto(`/lab/analytics?tab=feedback&${nestedWorkspace}`);
  const feedback = page.getByRole("region", { name: "Feedback by topic", exact: true });
  await feedback.getByRole("tab", { name: "Table", exact: true }).click();
  const positive = feedback.getByRole("link", { name: /Workspace invitations: Thumbs up/ });
  await expect(positive).toHaveText("1", { timeout: 8_000 });
  await positive.click();
  await expect(page.getByRole("link", { name: "Inviting a teammate", exact: true })).toBeVisible();
  await expect(page.getByRole("table", { name: "Conversations", exact: true }).locator("tbody tr")).toHaveCount(1);
});
