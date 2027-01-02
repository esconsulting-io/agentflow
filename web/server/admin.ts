import { fileURLToPath } from "node:url";
import { createNodeServer, type NodeEnv } from "./node-server.ts";

export function createAdminServer(env: NodeEnv) {
  return createNodeServer(env, fileURLToPath(new URL("../client", import.meta.url)));
}
