import type { AuthStrategy } from "@es-agentflow/sdk";
import { workspaceSession } from "../../src/lib/core-session.ts";

export type FixtureSession = ReturnType<typeof workspaceSession>;

export function fixtureSession(options: {
  endpoint: string;
  strategy: Pick<AuthStrategy, "headers"> & Partial<AuthStrategy>;
  extra_headers?: Record<string, string>;
  timeout?: number;
}): FixtureSession {
  const { strategy } = options;
  return workspaceSession(options.endpoint, {
    headers: () => strategy.headers(),
    refresh: () => strategy.refresh?.() ?? Promise.resolve(),
  }, options.extra_headers, options.timeout);
}
