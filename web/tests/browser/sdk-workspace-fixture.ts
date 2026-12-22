import type { BrowserContext, Page } from "@playwright/test";
import { callbackFixture } from "./auth0-fixture";
import { localOrigin } from "./local-origin.ts";
import { sdkApiFixture } from "../fixtures/sdk-agents-api";

async function clearAuth0Cache(context: BrowserContext, page: Page) {
  const cached = (await context.storageState()).origins.some(origin => origin.origin === localOrigin && origin.localStorage.some(item => item.name.startsWith("@@auth0spajs@@")));
  if (!cached) return;
  if (!page.url().startsWith(localOrigin)) {
    const blank = `${localOrigin}/__auth0-cache-reset`;
    await page.route(blank, route => route.fulfill({ contentType: "text/html", body: "" }));
    await page.goto(blank);
    await page.unroute(blank);
  }
  await page.evaluate(() => { for (const key of Object.keys(localStorage)) if (key.startsWith("@@auth0spajs@@")) localStorage.removeItem(key); });
}

export async function connect(context: BrowserContext, page: Page, query = "provider=standalone&scopeType=tenant", prepare?: (api: ReturnType<typeof sdkApiFixture>) => void, path = "/configuration/agents", accessToken?: string) {
  const api = sdkApiFixture();prepare?.(api);
  await context.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request();
    if (/^\/api\/agentflow\/api\/v1\/(tenants|scopes|admin\/scopes\/management)$/.test(new URL(request.url()).pathname)) {
      return route.fulfill({ status: 404, json: {detail: "Not Found"} });
    }
    const response = await api.fetcher(request.url(), { method: request.method(), headers: request.headers(), body: request.postDataBuffer() as BodyInit | null });
    if(api.lostResponses.delete(`${request.method()} ${new URL(request.url()).pathname.replace(/^.*\/api\/v1\//,'/api/v1/')}`)){await route.abort('connectionreset');return;}
    if (api.creation.loseResponse && request.method() === 'POST' && new URL(request.url()).pathname.includes('/knowledge-bases')) { api.creation.loseResponse = false;await route.abort('connectionreset');return; }
    const cursor = response.headers.get("x-next-cursor");
    await route.fulfill({ status: response.status, headers: { "content-type": response.headers.get("content-type") ?? "application/json", ...(cursor === null ? {} : { "x-next-cursor": cursor }) }, body: await response.text() }).catch(() => {});
  });
  await context.clearCookies({ name: /^(?:_legacy_)?auth0\.local-shared-client\.is\.authenticated$/ });
  await clearAuth0Cache(context, page);
  const auth = await callbackFixture(context, false, accessToken);
  await page.goto(`${path}${query ? `?${query}` : ""}`);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await auth.tokenRequested;auth.release();
  return { api, auth };
}
