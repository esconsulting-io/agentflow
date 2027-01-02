import { createAdminServer } from "./admin.ts";

const port = Number(process.env.PORT || 8080);
const host = process.env.HOST || "0.0.0.0";
const shutdownGraceMs = 8_000;

const server = createAdminServer(process.env);
server.listen(port, host, () => console.log(`AgentFlow web listening on ${host}:${port}`));

for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.once(signal, () => {
    server.close();
    setTimeout(() => server.closeAllConnections(), shutdownGraceMs).unref();
  });
}
