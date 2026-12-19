import type { BrowserContext } from "@playwright/test";
import { matchesApprovedRuntime, type ApprovedSignIn } from "./prerequisites.ts";

export async function openCallbackEntry(context: BrowserContext, approved: ApprovedSignIn, destination: string) {
  const apiPaths = new Set<string>();
  let tokenAccepted = false;
  context.on("request", (request) => {
    const url = new URL(request.url());
    if (url.origin === approved.baseURL && url.pathname.startsWith("/api/")) apiPaths.add(url.pathname);
  });
  context.on("response", (response) => {
    const url = new URL(response.url());
    if (url.origin === `https://${approved.domain}` && url.pathname === "/oauth/token" &&
      response.request().method() === "POST") tokenAccepted = response.ok();
  });
  const page = await context.newPage();
  const [response] = await Promise.all([
    page.waitForResponse((response) => response.url() === `${approved.baseURL}/api/runtime-config`, { timeout: 15_000 }),
    page.goto(`${approved.baseURL}${destination}`, { timeout: 15_000 }),
  ]);
  const config: unknown = await response.json();
  if (!response.ok() || !matchesApprovedRuntime(config, approved)) throw new Error("Invalid approved runtime");
  const prefix = config.agentflow.proxyPath;
  return {
    page,
    acceptedTokenResponse: () => tokenAccepted,
    requestedProtectedAPI: () => [...apiPaths].some((path) => path === prefix || path.startsWith(`${prefix}/`)),
  };
}
