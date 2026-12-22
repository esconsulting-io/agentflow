import { createClient, getAnalyticsApiV1ConversationTopicsAnalyticsGet } from "@es-agentflow/sdk";
import type { WorkspaceSession } from "./core-session.ts";
import { accessTokenClaims, principalId } from "./agents/grant.ts";
import { isLocalSession } from "./local-session.ts";
import { isTenantKey, tenantHeader } from "./standalone-access.ts";
import { createSwrCache } from "./query-cache.ts";
import {
  analyticsWeeks, parseTopicAnalytics, TopicAnalyticsError, type TopicAnalyticsRepository,
} from "./topic-analytics.ts";
import type { AuthorizedTenant } from "./sdk-tenant-access.ts";

function hasAnalyticsGrant(token: string, claimNamespace?: string) {
  const claims = accessTokenClaims(token);
  if (!claims) return false;
  const custom = claims.agentflow as { permissions?: unknown } | undefined;
  const permissions = [claims.permissions, claimNamespace && claims[`${claimNamespace}permissions`], custom?.permissions];
  const scopes = typeof claims.scope === "string" ? claims.scope.split(/\s+/) : [];
  for (const list of permissions) {
    if (Array.isArray(list)) scopes.push(...list.filter(item => typeof item === "string").map(item => item.trim()));
  }
  return scopes.some(scope => scope === "agentflow:admin" || scope === "agentflow:admin:*" || scope === "agentflow:*");
}

/** Uses Core's versioned tenant endpoint through the trusted workspace client and same-origin proxy. */
export function createSdkTopicAnalyticsRepository({
  client, tenant, claimNamespace, fetch: fetcher = fetch,
}: { client: WorkspaceSession; tenant?: AuthorizedTenant; claimNamespace?: string; fetch?: typeof fetch }): TopicAnalyticsRepository {
  const selectedTenant = tenant?.tenant ?? null;
  const cache = createSwrCache<ReturnType<typeof parseTopicAnalytics>>({ ttlMs: 120_000, maxEntries: 20 });
  return {
    async read(bounds, signal, options) {
      signal.throwIfAborted();
      analyticsWeeks(bounds);
      if (new Headers(client.transport.extra_headers).get(tenantHeader) !== selectedTenant ||
          tenant && (tenant.role !== "admin" || !isTenantKey(tenant.tenant))) {
        cache.clear();
        throw new TopicAnalyticsError("denied");
      }

      const authorization = new Headers(await client.auth.headers()).get("Authorization");
      signal.throwIfAborted();
      const bearer = /^Bearer (\S+)$/i.exec(authorization ?? "")?.[1], local = isLocalSession(client);
      if (!bearer && !local) {
        cache.clear();
        throw new TopicAnalyticsError("session");
      }
      // Inspect only the granted claims the stock Core guard recognizes. Core verifies the bearer.
      if (bearer && !hasAnalyticsGrant(bearer, claimNamespace)) {
        cache.clear();
        throw new TopicAnalyticsError("denied");
      }

      const principal = bearer ? principalId(bearer, client.auth.principalProvider) ?? bearer : "local";
      cache.setOwner(JSON.stringify([selectedTenant, principal]));
      const cacheKey = `${bounds.start}:${bounds.end}`;
      return cache.read(cacheKey, signal, async shared => {
        const headers = new Headers({ Accept: "application/json" });
        if (authorization) headers.set("Authorization", authorization);
        if (selectedTenant) headers.set(tenantHeader, selectedTenant);
        const requestSignal = AbortSignal.any([shared, AbortSignal.timeout(30_000)]);
        const api = createClient({
          baseUrl: client.endpoint, headers,
          fetch: async (input, init) => {
            const request = new Request(input, init);
            const response = await fetcher(request.url, {headers:request.headers, signal:request.signal, cache:"no-store", redirect:"error"});
            requestSignal.throwIfAborted();
            if (response.status === 401) { cache.clear(); throw new TopicAnalyticsError("session"); }
            if (response.status === 403) { cache.clear(); throw new TopicAnalyticsError("denied"); }
            if (response.status === 404 || response.status === 501) throw new TopicAnalyticsError("unavailable");
            if (!response.ok) throw new TopicAnalyticsError("error");
            return response;
          },
        });
        const {data:report} = await getAnalyticsApiV1ConversationTopicsAnalyticsGet({
          client:api, query:{start:bounds.start, end:bounds.end}, signal:requestSignal, throwOnError:true,
        });
        requestSignal.throwIfAborted();
        return parseTopicAnalytics(report, bounds);
      }, { force: options?.force });
    },
  };
}
