export const localPort = Number(process.env.AGENTFLOW_LOCAL_TEST_PORT ?? 5185);
if (!Number.isInteger(localPort) || localPort < 1024 || localPort > 65535) throw new Error("Invalid local test port.");
export const localOrigin = `http://127.0.0.1:${localPort}`;
