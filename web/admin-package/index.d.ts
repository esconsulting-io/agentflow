import type { Server } from "node:http";

/** Create an unbound HTTP server with the bundled Admin assets and runtime configuration. */
export function createAdminServer(env: Record<string, string | undefined>): Server;
