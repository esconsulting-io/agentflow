import type { Server } from "node:http";

export function createAdminServer(env: Record<string, string | undefined>): Server;
